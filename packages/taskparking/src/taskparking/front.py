"""The front: a thin FastMCP server the host launches. Stateless; every call
is forwarded to the daemon over IPC, or, with [remote] configured, to a hosted
TaskParking over HTTPS. Runs in the host's environment, so this is where the
origin agent and session id are detected.
"""

from __future__ import annotations

import os
from typing import Any

from taskparking import __version__
from taskparking.config import Config, load_config
from taskparking.daemon import connect
from taskparking.instructions import INSTRUCTIONS, RESUME_PROMPT
from taskparking.ipc import DaemonUnavailable, IpcClient, IpcError
from taskparking.remote import RemoteClient, RemoteError, machine_id
from taskparking.wakers import sessions


def _origin(explicit_session: str | None = None, explicit_agent: str | None = None,
            machine: str | None = None) -> dict[str, Any]:
    cwd = os.getcwd()
    agent = explicit_agent or sessions.detect_agent()
    session = explicit_session or sessions.current_session(agent, cwd)
    out = {"agent": agent, "session_id": session, "cwd": cwd}
    if machine:
        out["machine"] = machine  # remote mode: wakes come back through this machine's relay
    return out


def build_server(cfg: Config | None = None):
    from fastmcp import FastMCP
    from fastmcp.exceptions import ToolError

    cfg = cfg or load_config()
    mcp = FastMCP("taskparking", instructions=INSTRUCTIONS, version=__version__)
    state: dict[str, IpcClient | None] = {"ipc": None}
    remote = cfg.remote.url is not None
    machine = machine_id(cfg) if remote else None
    # Remote mode: an agent's "command" waker becomes a wake through this machine's relay.
    default_waker = cfg.wakers.default if remote else None

    def origin(session_id: str | None = None, origin_agent: str | None = None) -> dict[str, Any]:
        return _origin(session_id, origin_agent, machine)

    async def rpc(method: str, **params: Any) -> Any:
        if remote:
            try:
                return await RemoteClient.from_config(cfg).call(method, **params)
            except RemoteError as e:
                raise ToolError(f"hosted TaskParking ({cfg.remote.url}): {e}") from e
        try:
            if state["ipc"] is None:
                state["ipc"] = await connect(cfg)
            return await state["ipc"].call(method, **params)  # type: ignore[union-attr]
        except DaemonUnavailable as e:
            state["ipc"] = None
            raise ToolError(f"TaskParking daemon unavailable: {e}") from e
        except IpcError as e:
            raise ToolError(str(e)) from e

    @mcp.tool
    async def park(
        handoff: str,
        wait_on: dict[str, Any],
        waker: str | None = None,
        expires_in_hours: float | None = None,
        session_id: str | None = None,
        origin_agent: str | None = None,
        label: str | None = None,
        notify: list[str] | None = None,
    ) -> dict[str, Any]:
        """Park the current work until `wait_on` completes, then stop.

        handoff: the note a fresh agent or a person needs to continue (see server instructions for the template).
        wait_on: {"kind": "ticket"|"timer"|"webhook"|"event", ...} — see server instructions.
        waker: notify (default) | command (re-run this agent's session) | webhook | a configured target name.
        label: a few words people will recognise in notifications.
        notify: contact ids to tell (default: the configured default, usually you).
        session_id / origin_agent: only if auto-detection is wrong (check with parking_status).
        """
        return await rpc("park", handoff=handoff, wait_on=wait_on, origin=origin(session_id, origin_agent),
                         waker=waker or default_waker, expires_in_hours=expires_in_hours, label=label,
                         notify=notify)

    @mcp.tool
    async def call(
        server: str,
        tool: str,
        args: dict[str, Any] | None = None,
        handoff: str | None = None,
        waker: str | None = None,
        inline_wait_s: float = 20.0,
    ) -> dict[str, Any]:
        """Call a tool on an upstream MCP server with the Tasks extension declared on your behalf.

        Returns {"result": ...} if it finishes within inline_wait_s, otherwise parks it (needs `handoff`)
        and returns {"parked": true, "parked_id": ...}. Use for servers that only speak MCP Tasks.
        """
        return await rpc("call", server=server, tool=tool, args=args or {}, handoff=handoff,
                         origin=origin(), waker=waker or default_waker, inline_wait_s=inline_wait_s)

    @mcp.tool
    async def wait(parked_id: str, max_seconds: float = 30) -> dict[str, Any]:
        """Wait up to max_seconds (capped at 45) for a parked item. Returns the item, or still_waiting=true."""
        return await rpc("wait", parked_id=parked_id, max_seconds=max_seconds)

    @mcp.tool
    async def resume(parked_id: str) -> dict[str, Any]:
        """Get the handoff note, status and result of a parked item so you can continue the work."""
        return await rpc("resume", parked_id=parked_id)

    @mcp.tool
    async def park_note(parked_id: str, handoff: str) -> dict[str, Any]:
        """Replace the handoff note of an existing park (e.g. after `call` parked without one)."""
        return await rpc("park_note", parked_id=parked_id, handoff=handoff)

    @mcp.tool
    async def answer(parked_id: str, responses: dict[str, Any]) -> dict[str, Any]:
        """Answer a question an upstream task asked (park status input_required).

        responses: {<request_key>: <content dict>} — keys come from resume().result.input_requests.
        The task continues and you will be woken again when it finishes, so stop after calling this.
        """
        return await rpc("answer", parked_id=parked_id, responses=responses)

    @mcp.tool
    async def list_parked(status: str | None = None, server: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        """List parked items, optionally filtered by status (waiting|done|failed|...) or upstream server."""
        return await rpc("list", status=status, server=server, limit=limit)

    @mcp.tool
    async def cancel_parked(parked_id: str) -> dict[str, Any]:
        """Cancel an active wait and its upstream task where possible. Does not stop an in-progress wake."""
        return await rpc("cancel", parked_id=parked_id)

    @mcp.tool
    async def parking_status() -> dict[str, Any]:
        """Daemon health, the upstream servers TaskParking can reach by name, and how this session was detected."""
        o = origin()
        ping = await rpc("ping")
        if remote:
            return {"hosted": ping, "remote_url": cfg.remote.url, "origin": o,
                    "note": "Parks live on the hosted TaskParking. Run `taskparking relay` on this machine so "
                            "command wakes and desktop notifications reach it."}
        ups = await rpc("discover", cwd=o["cwd"])
        return {"daemon": ping, "origin": o, "upstreams": ups,
                "note": "If origin.agent/session_id look wrong, pass session_id/origin_agent to park()."}

    @mcp.prompt(name="resume")
    def resume_prompt(parked_id: str) -> str:
        """Resume a parked item by id."""
        return RESUME_PROMPT.format(parked_id=parked_id)

    return mcp


def serve(transport: str = "stdio", host: str = "127.0.0.1", port: int = 8765) -> None:
    mcp = build_server()
    if transport == "stdio":
        mcp.run(transport="stdio")
    else:
        mcp.run(transport="http", host=host, port=port)
