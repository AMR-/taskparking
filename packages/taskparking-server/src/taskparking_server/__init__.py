"""taskparking-server: make an MCP server TaskParking-compatible.

From one async function, `Parkable.tool()` registers:

1. `<name>`          — a `task=True` tool (MCP Tasks extension via fastmcp-tasks),
                       for hosts that speak Tasks. Falls back to a plain tool if
                       fastmcp-tasks is not installed.
2. `start_<name>`    — same parameters (plus optional `continuation`, convention v1.1, and
                       `callback_url` / `callback_secret`, convention level 3 v1.2);
                       returns a ticket immediately:
                       {"ticket_id", "status": "pending", "check_tool": "check_ticket", "poll_interval_s"}
3. `check_ticket`    — {"status": "pending"|"done"|"failed", "result"?, "error"?, "continuation"?}
   `cancel_ticket`   — best-effort cancel.
4. the `ticket.finished` event type (MCP Events extension, via fastmcp-events): subscribe with
   {"ticket_id": ...}; one event when it finishes. Poll and push; webhook too when you pass
   `events=EventsExtension(webhooks=WebhookDelivery(...))` and the server has sign-in.
5. callbacks: when a ticket with a callback_url finishes, its ticket.finished event is POSTed
   there in the Events webhook format, signed when a callback_secret was given
   (taskparking_server.callbacks).

Convention rules this package enforces:
- Tickets live in SQLite (default ~/.<server>/tickets.sqlite), so a fresh
  process can answer `check_ticket` for a ticket another process created.
- `TASKPARKING_WATCHER=1` means the caller is TaskParking's daemon: use
  `require_noninteractive()` in tools that would otherwise open a browser or
  prompt, so they fail fast instead.

This package never depends on the `taskparking` core.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import inspect
import logging
import os
import time
from datetime import timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from taskparking_server.callbacks import (
    LOCAL_DEV,
    STRICT,
    CallbackPolicy,
    CallbackRejected,
    check_callback,
    send_ticket_callback,
)
from taskparking_server.events import FinishedTicket, FinishedTickets, add_ticket_events, read_ticket_finished
from taskparking_server.tickets import Ticket, TicketStore, make_owner_id, owner_liveness

__all__ = ["Parkable", "Ticket", "TicketStore", "is_watcher", "require_noninteractive", "NonInteractiveError",
           "current_ticket", "CallbackPolicy", "CallbackRejected", "LOCAL_DEV", "STRICT", "send_ticket_callback",
           "FinishedTicket", "FinishedTickets", "add_ticket_events", "read_ticket_finished"]
__version__ = "0.2.0"

log = logging.getLogger("taskparking_server")


_CURRENT_TICKET: contextvars.ContextVar["Ticket | None"] = contextvars.ContextVar("taskparking_ticket", default=None)


def current_ticket() -> "Ticket | None":
    """The ticket the current background run belongs to (inside a tool started with start_<name>,
    or a recover hook's run_in_background). None when the tool was called directly. Use it to put
    `ticket_id` and `continuation` into a callback body."""
    return _CURRENT_TICKET.get()


class NonInteractiveError(RuntimeError):
    """Raised when a tool would need a human but is being called by TaskParking's daemon."""


def is_watcher() -> bool:
    return os.environ.get("TASKPARKING_WATCHER") == "1"


def require_noninteractive(what: str = "this operation") -> None:
    """Call before any step that opens a browser, prompts, or blocks on a human.
    Under TaskParking's daemon it raises so the park goes to blocked_auth instead of hanging."""
    if is_watcher():
        raise NonInteractiveError(
            f"{what} needs a human (auth or prompt), but the caller is TaskParking's daemon "
            "(TASKPARKING_WATCHER=1). Re-run the server interactively once, then resume."
        )


Recover = Callable[["Ticket", "Parkable"], Awaitable[None]]


class Parkable:
    def __init__(
        self,
        mcp: Any,
        store_path: str | Path | None = None,
        tasks: bool = True,
        recover: Recover | None = None,
        rerun_on_restart: bool = False,
        heartbeat_s: float = 10.0,
        stale_after_s: float = 60.0,
        events: Any = True,
        callbacks: CallbackPolicy | None = STRICT,
    ):
        """
        mcp:               a fastmcp.FastMCP instance
        store_path:        SQLite file for tickets (default ~/.<server-name>/tickets.sqlite; ":memory:" for tests)
        tasks:             also register task=True tools (needs fastmcp-tasks)
        recover:           async (ticket, parkable) -> None. Called when check_ticket finds a pending ticket
                           whose owning process is gone (orphaned). Use it when the work lives elsewhere (a Slack
                           thread, a remote job) and can be re-attached; call parkable.store.finish(...) when done,
                           or parkable.run_in_background(ticket, coro) to do it asynchronously.
        rerun_on_restart:  if no `recover` is given, re-run the original function for orphaned tickets.
                           Default False: orphaned tickets are marked failed with a clear error.
        heartbeat_s:       how often this process refreshes heartbeat_at on tickets it is working on.
        stale_after_s:     a ticket owned by another host (or an unknown PID) is orphaned once its heartbeat is this old.
                           Same-host owners are checked directly by PID.
        events:            offer the `ticket.finished` event type (needs fastmcp-events). True: a default
                           EventsExtension (poll and push); an EventsExtension instance: use that one (for
                           example with webhooks=WebhookDelivery(...)); False: no events.
        callbacks:         start tools accept callback_url / callback_secret and POST the ticket.finished
                           event there (https and public addresses only by default; LOCAL_DEV allows
                           http://127.0.0.1 for local testing). None: no callback arguments.
        """
        self.mcp = mcp
        name = getattr(mcp, "name", "mcp-server")
        if store_path is None:
            store_path = Path.home() / f".{name.lower().replace(' ', '-')}" / "tickets.sqlite"
        self.store = TicketStore(store_path)
        self.recover = recover
        self.rerun_on_restart = rerun_on_restart
        self._fns: dict[str, Callable[..., Awaitable[Any]]] = {}
        self._running: dict[str, asyncio.Task[Any]] = {}
        self._ticket_tools_registered = False
        self.owner = make_owner_id()
        self.heartbeat_s = heartbeat_s
        self.stale_after_s = stale_after_s
        self._heartbeat_task: asyncio.Task[Any] | None = None
        self.callbacks = callbacks
        self._callback_tasks: set[asyncio.Task[Any]] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        if callbacks is not None:
            self.store.on_finish = self._on_finish
        self.events_ext: Any = None
        if events:
            self._add_events(events)
        self.tasks_enabled = False
        if tasks:
            try:
                from fastmcp_tasks import TasksExtension  # type: ignore

                mcp.add_extension(TasksExtension())
                self.tasks_enabled = True
            except ImportError:
                log.warning("fastmcp-tasks not installed; registering plain tools only (ticket tools still work)")
            except Exception as e:  # noqa: BLE001 — e.g. extension already registered
                log.debug("TasksExtension registration skipped: %s", e)
                self.tasks_enabled = True

    def _add_events(self, events: Any) -> None:
        try:
            from fastmcp_events import EventsExtension  # type: ignore
        except ImportError:
            log.warning("fastmcp-events not installed; no ticket.finished event (ticket tools still work)")
            return
        ext = events if isinstance(events, EventsExtension) else EventsExtension()
        try:
            self.mcp.add_extension(ext)
        except Exception as e:  # noqa: BLE001 — e.g. the caller already added this extension
            log.debug("EventsExtension registration skipped: %s", e)
        add_ticket_events(ext, self.store)
        self.events_ext = ext

    # -- callbacks ---------------------------------------------------------------

    def _on_finish(self, ticket_id: str) -> None:
        """TicketStore calls this after every finish (also from recover hooks that call store.finish)."""
        t = self.store.get(ticket_id)
        if t is None or not t.callback_url or self.callbacks is None:
            return
        coro = self._send_callback(t)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            task = loop.create_task(coro)
            self._callback_tasks.add(task)
            task.add_done_callback(self._callback_tasks.discard)
        elif self._loop is not None and self._loop.is_running():
            asyncio.run_coroutine_threadsafe(coro, self._loop)
        else:
            coro.close()
            log.warning("ticket %s finished outside the server's event loop; callback not sent", ticket_id)

    async def _send_callback(self, t: Ticket) -> dict[str, Any]:
        assert self.callbacks is not None and t.callback_url
        out = await send_ticket_callback(t.callback_url, t.callback_secret, t.check_response(), t.updated_at,
                                         self.callbacks)
        if not out.get("delivered"):
            log.warning("callback for ticket %s not delivered: %s", t.id, out.get("error"))
        return out

    async def drain_callbacks(self, timeout: float | None = None) -> None:
        """Wait for callbacks being sent (tests; shutdown)."""
        if self._callback_tasks:
            await asyncio.wait(list(self._callback_tasks), timeout=timeout)

    # -- decorator -----------------------------------------------------------

    def tool(self, name: str | None = None, poll_interval_s: float = 5.0, description: str | None = None, **tool_kwargs: Any):
        def deco(fn: Callable[..., Awaitable[Any]]):
            if not inspect.iscoroutinefunction(fn):
                raise TypeError("Parkable.tool requires an async function")
            tool_name = name or fn.__name__
            self._fns[tool_name] = fn
            doc = description or (fn.__doc__ or "").strip()

            # 1) the real tool, as an MCP task when possible
            kw = dict(tool_kwargs)
            if self.tasks_enabled:
                try:
                    from fastmcp.utilities.tasks import TaskConfig  # type: ignore

                    kw.setdefault("task", TaskConfig(mode="optional", poll_interval=timedelta(seconds=poll_interval_s)))
                except Exception:  # noqa: BLE001
                    kw.setdefault("task", True)
            self.mcp.tool(name=tool_name, description=doc or None, **kw)(fn)

            # 2) start_<name>: same signature (+ optional continuation and callback arguments), returns a ticket
            fn_sig = inspect.signature(fn)
            own_continuation = "continuation" in fn_sig.parameters  # the tool already uses the name
            # callback arguments only if enabled and the tool doesn't already use the names
            take_callback = self.callbacks is not None and not ({"callback_url", "callback_secret"}
                                                                & set(fn_sig.parameters))

            @functools.wraps(fn)
            async def start(*args: Any, **kwargs: Any) -> dict[str, Any]:
                continuation = None if own_continuation else kwargs.pop("continuation", None)
                callback_url = kwargs.pop("callback_url", None) if take_callback else None
                callback_secret = kwargs.pop("callback_secret", None) if take_callback else None
                if take_callback:
                    check_callback(callback_url, callback_secret, self.callbacks)  # raises CallbackRejected
                    self._loop = asyncio.get_running_loop()
                bound = fn_sig.bind(*args, **kwargs)
                bound.apply_defaults()
                t = self.store.create(tool_name, dict(bound.arguments), owner=self.owner, continuation=continuation,
                                      callback_url=callback_url, callback_secret=callback_secret)
                self._launch(t)
                return {"ticket_id": t.id, "status": "pending", "check_tool": "check_ticket",
                        "poll_interval_s": poll_interval_s,
                        "hint": f"Poll check_ticket(ticket_id) — or park it with TaskParking: "
                                f"wait_on={{'kind':'ticket','server':'<this server>','tool':'check_ticket','args':{{'ticket_id':'{t.id}'}}}}"}

            start.__name__ = f"start_{tool_name}"
            start.__qualname__ = start.__name__
            start.__doc__ = (f"Start `{tool_name}` in the background and return a ticket to poll with check_ticket. "
                             + doc + ("" if own_continuation else
                                      " Optional `continuation`: any text (≤16 KB) returned verbatim by check_ticket "
                                      "and in callbacks, for callers that keep no state of their own.")
                             + ("" if not take_callback else
                                " Optional `callback_url` (https) and `callback_secret` (whsec_...): when the ticket "
                                "finishes, a ticket.finished event (MCP Events webhook format) is POSTed there, "
                                "signed with the secret. TaskParking's park reply gives both as `callback`."))
            # The wrapper's return annotation must not leak fn's; FastMCP builds output schema from it.
            ann = {k: v for k, v in fn.__annotations__.items() if k != "return"}
            extra = ([] if own_continuation else ["continuation"]) + (["callback_url", "callback_secret"]
                                                                      if take_callback else [])
            if extra:
                params = list(fn_sig.parameters.values())
                at = next((i for i, p in enumerate(params) if p.kind is inspect.Parameter.VAR_KEYWORD), len(params))
                for name_ in reversed(extra):
                    params.insert(at, inspect.Parameter(name_, inspect.Parameter.KEYWORD_ONLY, default=None,
                                                        annotation=Optional[str]))
                    ann[name_] = Optional[str]
                start.__signature__ = fn_sig.replace(parameters=params, return_annotation=dict)  # type: ignore[attr-defined]
            start.__annotations__ = {**ann, "return": dict}
            self.mcp.tool(name=start.__name__, task=False)(start)

            self._register_ticket_tools()
            return fn

        return deco

    # -- ticket tools ----------------------------------------------------------

    def _register_ticket_tools(self) -> None:
        if self._ticket_tools_registered:
            return
        self._ticket_tools_registered = True

        @self.mcp.tool(name="check_ticket", task=False)
        async def check_ticket(ticket_id: str) -> dict[str, Any]:
            """Check a ticket from start_<tool>. Returns {"status": "pending"|"done"|"failed", "result"?, "error"?}."""
            t = self.store.get(ticket_id)
            if t is None:
                return {"status": "failed", "error": f"unknown ticket {ticket_id!r}"}
            if t.status == "pending" and self.is_orphaned(t):
                await self._take_over(t)
                t = self.store.get(ticket_id) or t
            return t.check_response()

        @self.mcp.tool(name="cancel_ticket", task=False)
        async def cancel_ticket(ticket_id: str) -> dict[str, Any]:
            """Cancel a pending ticket (best effort)."""
            task = self._running.pop(ticket_id, None)
            if task:
                task.cancel()
            ok = self.store.finish(ticket_id, status="failed", error="cancelled")
            return {"ticket_id": ticket_id, "cancelled": ok}

    # -- execution -------------------------------------------------------------

    def _launch(self, t: Ticket) -> None:
        fn = self._fns[t.tool]
        self.run_in_background(t, fn(**t.args))

    def run_in_background(self, t: Ticket, coro: Awaitable[Any]) -> None:
        """Run `coro` for ticket `t` in this process: heartbeat while it runs, then finish the ticket
        with its return value (or failure). Use from a `recover` hook to resume work asynchronously."""

        async def run() -> None:
            _CURRENT_TICKET.set(t)  # this task's own context; visible to `coro` as it runs
            try:
                result = await coro
                if not self.store.finish(t.id, status="done", result=result, owner=self.owner):
                    log.warning("ticket %s finished here but is no longer ours (taken over or already closed)", t.id)
            except asyncio.CancelledError:
                self.store.finish(t.id, status="failed", error="cancelled", owner=self.owner)
                raise
            except Exception as e:  # noqa: BLE001
                self.store.finish(t.id, status="failed", error=f"{type(e).__name__}: {e}", owner=self.owner)
            finally:
                self._running.pop(t.id, None)

        self._running[t.id] = asyncio.create_task(run())
        self._ensure_heartbeat()

    def _ensure_heartbeat(self) -> None:
        if self._heartbeat_task is None or self._heartbeat_task.done():
            self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())

    async def _heartbeat_loop(self) -> None:
        while self._running:
            self.store.heartbeat(list(self._running), self.owner)
            await asyncio.sleep(self.heartbeat_s)

    def is_orphaned(self, t: Ticket) -> bool:
        """A pending ticket nobody is working on: not ours, and its owner is provably dead or silent too long."""
        if t.id in self._running or t.owner == self.owner:
            return False
        liveness = owner_liveness(t.owner)
        if liveness == "alive":
            return False  # same host, PID exists: never steal, however stale the heartbeat (sleep, blocked loop)
        if liveness == "dead":
            return True
        hb = t.heartbeat_at if t.heartbeat_at is not None else t.created_at
        return (time.time() - hb) > self.stale_after_s

    async def _take_over(self, t: Ticket) -> None:
        if not self.store.claim(t.id, t.owner, self.owner):
            return  # someone else claimed it first
        if self.recover is not None:
            try:
                await self.recover(t, self)
            except Exception as e:  # noqa: BLE001
                self.store.finish(t.id, status="failed", error=f"recover failed: {type(e).__name__}: {e}")
            return
        if self.rerun_on_restart and t.tool in self._fns:
            self._launch(t)
            return
        self.store.finish(
            t.id, status="failed",
            error="the server process working on this ticket stopped, and no recovery is configured "
                  "(Parkable(recover=...) or rerun_on_restart=True)",
        )
