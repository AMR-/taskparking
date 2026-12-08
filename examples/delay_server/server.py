"""delay-server: a hostable MCP server whose only job is to take a specified amount of time.

Use it to exercise agents that use TaskParking: the agent asks for a delay,
should park instead of blocking, and is resumed when the delay ends. No
tokens are spent on this side, results are deterministic, and anyone can
host it (Dockerfile, fly.toml and render.yaml are next to this file).

Tools (via taskparking-server, so every host is covered):
  delay(seconds, payload?, callback_url?, callback_secret?)    -> payload, after `seconds`
  delay_until(at, payload?, callback_url?, callback_secret?)   -> payload, at ISO time `at`
  start_delay / start_delay_until                -> ticket, immediately
  check_ticket(ticket_id) / cancel_ticket(ticket_id)
  now()                                          -> server time (so agents can compute "at")

`payload` (any JSON) is returned unchanged, with timing info, so a test can
prove the resumed agent got exactly what it asked for.

`callback_url` / `callback_secret`: if given, the server POSTs a `ticket.finished`
event there when the delay ends (convention level 3, MCP Events webhook format),
signed with the secret (Standard Webhooks). Pass a TaskParking webhook park's
`callback` values and the park completes by push instead of polling.
DELAY_CALLBACKS=strict (set in the Dockerfile, so every hosted copy) allows only https
callbacks to public addresses; run locally, http://127.0.0.1 receivers work too.

Hosting limits (env): MAX_DELAY_S (default 86400), MAX_PENDING (default 1000),
DELAY_DB (sqlite path, default ./delay-tickets.sqlite), PORT (default 8080),
HOST (default 0.0.0.0), DELAY_CALLBACKS (strict | local; default local, the Dockerfile sets strict).

Run locally:  uv run python examples/delay_server/server.py            (HTTP :8080)
              uv run python examples/delay_server/server.py --stdio
Hosted demo:  see README.md in this directory.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import os
import secrets
import sys
import time
from typing import Any

from fastmcp import FastMCP
from taskparking_server import LOCAL_DEV, CallbackPolicy, Parkable, current_ticket, send_ticket_callback
from taskparking_server.callbacks import check_callback

log = logging.getLogger("delay-server")

MAX_DELAY_S = float(os.environ.get("MAX_DELAY_S", "86400"))
MAX_PENDING = int(os.environ.get("MAX_PENDING", "1000"))
# A hosted copy must not POST into its own network for whoever calls it, so the Dockerfile sets
# DELAY_CALLBACKS=strict (https, public addresses only). Locally, callbacks to http://127.0.0.1 work.
CALLBACKS = CallbackPolicy() if os.environ.get("DELAY_CALLBACKS", "local") == "strict" else LOCAL_DEV

mcp = FastMCP(
    "delay-server",
    instructions=(
        "A server that takes exactly as long as you ask. If the delay is longer than about a minute, "
        "do not block on `delay`: call `start_delay` (or `start_delay_until`) to get a ticket and park it "
        "with TaskParking, or pass the park's `callback` values as callback_url and callback_secret. "
        "`now` returns server time."
    ),
)


# -- callbacks -------------------------------------------------------------------

async def _finish(started_at: float, due_at: float, payload: Any, callback_url: str | None,
                  callback_secret: str | None = None) -> dict[str, Any]:
    await asyncio.sleep(max(0.0, due_at - time.time()))
    result = {
        "payload": payload,
        "requested_at": started_at,
        "due_at": due_at,
        "completed_at": time.time(),
        "late_by_s": round(max(0.0, time.time() - due_at), 3),
    }
    if callback_url:
        result["callback"] = "delivered"  # the POSTed body is what the park stores, so set it first
        # A ticket.finished event (docs/SERVER_CONVENTION.md, level 3): its data has the same shape as
        # check_ticket, including ticket_id and the caller's continuation (v1.1) when there is one.
        t = current_ticket()
        body: dict[str, Any] = {"status": "done", "ticket_id": t.id if t else "delay-" + secrets.token_hex(4),
                                "result": result}
        if t is not None:
            body["tool"] = t.tool
            if t.continuation is not None:
                body["continuation"] = t.continuation
        sent = await send_ticket_callback(callback_url, callback_secret, body, time.time(), CALLBACKS)
        if not sent["delivered"]:
            result["callback"] = f"failed: {sent.get('error')}"
            log.warning("callback for %s not delivered: %s", body["ticket_id"], sent.get("error"))
    return result


def _check_limits(seconds: float) -> None:
    if seconds < 0:
        raise ValueError("delay must be >= 0")
    if seconds > MAX_DELAY_S:
        raise ValueError(f"delay {seconds:.0f}s exceeds this server's MAX_DELAY_S={MAX_DELAY_S:.0f}")
    pending = len(parkable.store.pending())
    if pending >= MAX_PENDING:
        raise RuntimeError(f"server busy: {pending} delays pending (MAX_PENDING={MAX_PENDING}); try later")


def _parse_at(at: str) -> float:
    t = dt.datetime.fromisoformat(at.replace("Z", "+00:00"))
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)  # naive times are UTC on a hosted server
    return t.timestamp()


# -- recovery: any instance can finish a delay on schedule ----------------------

async def recover(ticket, pk: Parkable) -> None:
    args = ticket.args
    if ticket.tool == "delay":
        due = ticket.created_at + float(args.get("seconds", 0))
    elif ticket.tool == "delay_until":
        due = _parse_at(args["at"])
    else:
        pk.store.finish(ticket.id, status="failed", error=f"cannot recover {ticket.tool}")
        return
    pk.run_in_background(ticket, _finish(ticket.created_at, due, args.get("payload"), args.get("callback_url"),
                                         args.get("callback_secret")))


parkable = Parkable(
    mcp,
    store_path=os.environ.get("DELAY_DB", "./delay-tickets.sqlite"),
    recover=recover,
    heartbeat_s=5.0,
    stale_after_s=30.0,
)


# -- tools -------------------------------------------------------------------------

@parkable.tool(poll_interval_s=5)
async def delay(seconds: float, payload: Any = None, callback_url: str | None = None,
                callback_secret: str | None = None) -> dict:
    """Wait `seconds`, then return `payload` with timing info. For long delays use start_delay + TaskParking."""
    _check_limits(seconds)
    check_callback(callback_url, callback_secret, CALLBACKS)
    started = time.time()
    return await _finish(started, started + seconds, payload, callback_url, callback_secret)


@parkable.tool(poll_interval_s=5)
async def delay_until(at: str, payload: Any = None, callback_url: str | None = None,
                      callback_secret: str | None = None) -> dict:
    """Wait until ISO-8601 time `at` (UTC if no offset), then return `payload`. See `now` for server time."""
    due = _parse_at(at)
    _check_limits(due - time.time())
    check_callback(callback_url, callback_secret, CALLBACKS)
    return await _finish(time.time(), due, payload, callback_url, callback_secret)


@mcp.tool
def now() -> dict:
    """Server time, so you can compute an `at` for delay_until."""
    t = time.time()
    return {"epoch": t, "iso": dt.datetime.fromtimestamp(t, tz=dt.timezone.utc).isoformat(),
            "max_delay_s": MAX_DELAY_S}


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(_request):  # type: ignore[no-untyped-def]
    from starlette.responses import JSONResponse

    return JSONResponse({"ok": True, "pending": len(parkable.store.pending())})


if __name__ == "__main__":
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
    if "--stdio" in sys.argv:
        mcp.run(transport="stdio")
    else:
        mcp.run(transport="http", host=os.environ.get("HOST", "0.0.0.0"), port=int(os.environ.get("PORT", "8080")))
