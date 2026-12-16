"""taskparking-server: make an MCP server TaskParking-compatible.

From one async function, `Parkable.tool()` registers:

1. `<name>`          — a `task=True` tool (MCP Tasks extension via fastmcp-tasks),
                       for hosts that speak Tasks, unless Tasks is disabled.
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
import concurrent.futures
import contextvars
import functools
import hashlib
import inspect
import logging
import math
import os
import secrets
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable, Coroutine, Optional

from fastmcp.exceptions import AuthorizationError
from fastmcp.server.auth import AccessToken
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.extensions import ServerExtension
from fastmcp.utilities.versions import VersionSpec
from fastmcp_events import EventsExtension
from fastmcp_tasks import TasksExtension

from taskparking_server.callbacks import (
    LOCAL_DEV,
    STRICT,
    CallbackPolicy,
    CallbackRejected,
    check_callback,
    send_ticket_callback,
)
from taskparking_server.events import FinishedTicket, FinishedTickets, add_ticket_events, read_ticket_finished
from taskparking_server.tickets import _FINISH_LEASE, Ticket, TicketStore, make_owner_id, owner_liveness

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
    Raises NonInteractiveError instead of hanging. A background ticket records a failed outcome."""
    if is_watcher():
        raise NonInteractiveError(
            f"{what} needs a human (auth or prompt), but the caller is TaskParking's daemon "
            "(TASKPARKING_WATCHER=1). Re-run the server interactively once, then resume."
        )


Recover = Callable[["Ticket", "Parkable"], Awaitable[None]]
TicketPrincipal = Callable[[AccessToken], str | None]


@dataclass
class _Attempt:
    owner: str
    task: asyncio.Task[None] | None = None
    entered: bool = False
    cancel_requested: bool = False


@dataclass
class _Handoff:
    parkable: "Parkable"
    ticket: Ticket
    work: Coroutine[Any, Any, Any] | None = None
    open: bool = True


_RECOVERY: contextvars.ContextVar[_Handoff | None] = contextvars.ContextVar("ticket_recovery", default=None)


def _observe_interrupted_start(task: asyncio.Task[Ticket]) -> None:
    if not task.cancelled() and task.exception() is not None:
        log.error("could not reconcile an interrupted ticket start", exc_info=task.exception())


class _CallbackLifecycle(ServerExtension):
    identifier = "org.taskparking/ticket-callbacks"

    def __init__(self, parkable: "Parkable"):
        self.parkable = parkable

    @asynccontextmanager
    async def lifespan(self):
        self.parkable._loop = asyncio.get_running_loop()
        try:
            yield
        finally:
            await self.parkable.drain_callbacks(timeout=1)


class Parkable:
    def __init__(
        self,
        mcp: Any,
        store_path: str | Path | None = None,
        tasks: bool | TasksExtension = True,
        recover: Recover | None = None,
        rerun_on_restart: bool = False,
        heartbeat_s: float = 10.0,
        stale_after_s: float = 60.0,
        events: bool | EventsExtension = True,
        callbacks: CallbackPolicy | None = STRICT,
        *,
        ticket_principal: TicketPrincipal | None = None,
        max_pending_tickets: int | None = None,
    ):
        """
        mcp:               a fastmcp.FastMCP instance
        store_path:        SQLite file for tickets (default ~/.<server-name>/tickets.sqlite; ":memory:" for tests)
        tasks:             True creates a TasksExtension, or pass an unregistered instance.
                           False skips installing Tasks and defaults the direct tools to inline.
        recover:           async (ticket, parkable) -> None. Called when check_ticket finds a pending ticket
                           whose owning process is gone (orphaned). Use it when the work lives elsewhere (a Slack
                           thread, a remote job) and can be re-attached; finish the ticket under its new lease,
                           or call parkable.run_in_background(ticket, coro) once before returning.
        rerun_on_restart:  if no `recover` is given, re-run orphaned tickets with JSON-only bound
                           argument values and a compatible tool signature. Other snapshots fail.
        heartbeat_s:       how often this process refreshes heartbeat_at on tickets it is working on.
        stale_after_s:     a ticket owned by another host (or an unknown PID) is orphaned once its heartbeat is this old.
                           Same-host owners are checked directly by PID.
        events:            True creates an EventsExtension for `ticket.finished` (poll and push), or
                           pass an unregistered instance (e.g. with webhooks). False skips Events.
        callbacks:         start tools accept callback_url / callback_secret and POST the ticket.finished
                           event there (https and public addresses only by default; LOCAL_DEV allows
                           http://127.0.0.1 for local testing). None: no callback arguments.
        ticket_principal:  required for authenticated ticket use. Map a verified FastMCP AccessToken to
                           a stable, provider-namespaced owner key, or None to deny. Without it only
                           trusted unauthenticated local callers may use tickets.
        max_pending_tickets: optional SQLite-wide admission limit for ticket starts (not direct MCP calls).
        """
        if (not math.isfinite(heartbeat_s) or not math.isfinite(stale_after_s)
                or not 0 < heartbeat_s < stale_after_s):
            raise ValueError("ticket heartbeat must be positive and shorter than the stale lease interval")
        if ticket_principal is not None and not callable(ticket_principal):
            raise TypeError("ticket_principal must be an owner resolver")
        if not isinstance(tasks, (bool, TasksExtension)):
            raise TypeError("tasks must be a bool or a TasksExtension")
        if not isinstance(events, (bool, EventsExtension)):
            raise TypeError("events must be a bool or an EventsExtension")
        self.mcp = mcp
        self.ticket_principal = ticket_principal
        if max_pending_tickets is not None and max_pending_tickets < 1:
            raise ValueError("max_pending_tickets must be positive")
        self.max_pending_tickets = max_pending_tickets
        name = getattr(mcp, "name", "mcp-server")
        if store_path is None:
            store_path = Path.home() / f".{name.lower().replace(' ', '-')}" / "tickets.sqlite"
        self.store = TicketStore(store_path)
        self.recover = recover
        self.rerun_on_restart = rerun_on_restart
        self._fns: dict[str, Callable[..., Awaitable[Any]]] = {}
        self._source_access: dict[str, Callable[[Any], Awaitable[bool]]] = {}
        self._running: dict[str, _Attempt] = {}
        self._ticket_tools_registered = False
        self.owner = make_owner_id()
        self.heartbeat_s = heartbeat_s
        self.stale_after_s = stale_after_s
        self._heartbeat_task: asyncio.Task[Any] | None = None
        self.callbacks = callbacks
        self._callback_tasks: set[concurrent.futures.Future[dict[str, Any]]] = set()
        self._callback_lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self.tasks_enabled = tasks is not False
        if tasks is not False:
            mcp.add_extension(TasksExtension() if tasks is True else tasks)
        self.events_ext: EventsExtension | None = None
        # A minimal, inline-only stand-in can exercise the plain ticket tools
        # without extension support. Explicit extension instances still require it.
        has_extensions = hasattr(mcp, "add_extension")
        if isinstance(events, EventsExtension) or (events is True and has_extensions):
            ext = EventsExtension() if events is True else events
            mcp.add_extension(ext)
            add_ticket_events(ext, self.store, lookup=self._visible_ticket, scoped=self.ticket_principal is not None)
            self.events_ext = ext
        if callbacks is not None:
            self._callback_slots = threading.BoundedSemaphore(callbacks.max_in_flight)
            self.store.on_finish = self._on_finish
            if has_extensions:
                mcp.add_extension(_CallbackLifecycle(self))

    def _principal(self) -> str | None:
        token = get_access_token()
        if self.ticket_principal is None:
            if token is not None or getattr(self.mcp, "auth", None) is not None:
                raise AuthorizationError("Authenticated tickets require an owner resolver")
            return None
        if token is not None and (token.expires_at is None or token.expires_at > time.time()):
            try:
                key = self.ticket_principal(token)
                if isinstance(key, str) and key.strip() and len(key) <= 1024:
                    return hashlib.sha256(key.encode()).hexdigest()
            except Exception:
                log.warning("ticket owner resolver failed")
        raise AuthorizationError("No authenticated ticket owner")

    async def _visible_ticket(self, ticket_id: str) -> Ticket | None:
        principal = self._principal()
        return await asyncio.to_thread(self.store.get_visible, ticket_id, principal)

    def _on_finish(self, ticket_id: str) -> None:
        t = self.store.get(ticket_id)
        if t is None or not t.callback_url or self.callbacks is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = self._loop
        if loop is None or not loop.is_running():
            log.warning("ticket %s finished outside the server's event loop; callback not sent", ticket_id)
            return
        coro = self._send_callback(t)
        try:
            task = asyncio.run_coroutine_threadsafe(coro, loop)
        except RuntimeError:
            coro.close()
            log.warning("ticket %s finished while the server loop was stopping; callback not sent", ticket_id)
            return
        with self._callback_lock:
            self._callback_tasks.add(task)
        task.add_done_callback(self._callback_done)

    def _callback_done(self, task: concurrent.futures.Future[dict[str, Any]]) -> None:
        with self._callback_lock:
            self._callback_tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("ticket callback failed unexpectedly", exc_info=task.exception())

    async def _send_callback(self, t: Ticket) -> dict[str, Any]:
        assert self.callbacks is not None and t.callback_url
        try:
            out = await send_ticket_callback(t.callback_url, t.callback_secret, t.check_response(), t.updated_at,
                                             self.callbacks, _attempts=self._callback_slots)
        finally:
            await asyncio.to_thread(self.store.clear_callback, t.id)
        if not out.get("delivered"):
            log.warning("callback for ticket %s not delivered: %s", t.id, out.get("error"))
        return out

    async def drain_callbacks(self, timeout: float | None = None) -> None:
        """Wait for callbacks being sent (tests; shutdown)."""
        with self._callback_lock:
            pending = [asyncio.wrap_future(task) for task in self._callback_tasks]
        if pending:
            for future in pending:
                future.add_done_callback(lambda completed: None if completed.cancelled() else completed.exception())
            await asyncio.wait(pending, timeout=timeout)

    def tool(self, name: str | None = None, poll_interval_s: float = 5.0, description: str | None = None, **tool_kwargs: Any):
        def deco(fn: Callable[..., Awaitable[Any]]):
            if not inspect.iscoroutinefunction(fn):
                raise TypeError("Parkable.tool requires an async function")
            tool_name = name or fn.__name__
            if tool_name in self._fns:
                raise ValueError(f"duplicate parkable tool: {tool_name}")
            doc = description or (fn.__doc__ or "").strip()

            kw = dict(tool_kwargs)
            enabled = kw.pop("enabled", True)
            if not isinstance(enabled, bool):
                raise TypeError("enabled must be a bool")
            if self.tasks_enabled:
                from fastmcp.utilities.tasks import TaskConfig

                kw.setdefault("task", TaskConfig(mode="optional", poll_interval=timedelta(seconds=poll_interval_s)))
            else:
                kw.setdefault("task", False)
            self.mcp.tool(name=tool_name, description=doc or None, **kw)(fn)

            version = kw.get("version")
            version_spec = VersionSpec(eq=str(version)) if version is not None else None
            lookup_tool = getattr(self.mcp, "get_tool", None)

            async def source_visible(_context: Any) -> bool:
                # Check the original registered component, so auth predicates
                # depending on its name, tags or metadata see their original input.
                if lookup_tool is None:
                    return enabled and kw.get("auth") is None
                original = await lookup_tool(tool_name, version_spec)
                return getattr(original, "fn", None) is fn

            fn_sig = inspect.signature(fn, eval_str=True)
            own_continuation = "continuation" in fn_sig.parameters  # the tool already uses the name
            # callback arguments only if enabled and the tool doesn't already use the names
            take_callback = self.callbacks is not None and not ({"callback_url", "callback_secret"}
                                                                & set(fn_sig.parameters))

            @functools.wraps(fn)
            async def start(*args: Any, **kwargs: Any) -> dict[str, Any]:
                if not await source_visible(None):
                    raise AuthorizationError("Tool unavailable")
                principal = self._principal()
                continuation = None if own_continuation else kwargs.pop("continuation", None)
                callback_url = kwargs.pop("callback_url", None) if take_callback else None
                callback_secret = kwargs.pop("callback_secret", None) if take_callback else None
                if take_callback:
                    check_callback(callback_url, callback_secret, self.callbacks)  # raises CallbackRejected
                self._loop = asyncio.get_running_loop()
                bound = fn_sig.bind(*args, **kwargs)
                bound.apply_defaults()
                interrupted = False

                async def accept() -> Ticket:
                    ticket = await asyncio.to_thread(
                        self.store.create, tool_name, dict(bound.arguments), owner=self.owner, continuation=continuation,
                        callback_url=callback_url, callback_secret=callback_secret, principal=principal,
                        max_pending=self.max_pending_tickets,
                    )
                    if interrupted:
                        await asyncio.to_thread(self.store.finish, ticket.id, status="failed",
                                                error="start interrupted before dispatch", owner=self.owner)
                    else:
                        self._supervise(ticket, lambda: fn(*bound.args, **bound.kwargs))
                    return ticket

                accepting = asyncio.create_task(accept())
                try:
                    t = await asyncio.shield(accepting)
                except asyncio.CancelledError:
                    # A queued SQLite write cannot be cancelled reliably. If it
                    # commits after disconnect, close the row without dispatch.
                    interrupted = True
                    accepting.add_done_callback(_observe_interrupted_start)
                    raise
                out = {"ticket_id": t.id, "status": "pending", "check_tool": "check_ticket",
                       "poll_interval_s": poll_interval_s}
                if continuation is not None:
                    out["continuation"] = t.continuation
                return out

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
            params = list(fn_sig.parameters.values())
            ann = {p.name: p.annotation for p in params if p.annotation is not inspect.Parameter.empty}
            extra = ([] if own_continuation else ["continuation"]) + (["callback_url", "callback_secret"]
                                                                      if take_callback else [])
            at = next((i for i, p in enumerate(params) if p.kind is inspect.Parameter.VAR_KEYWORD), len(params))
            for name_ in reversed(extra):
                params.insert(at, inspect.Parameter(name_, inspect.Parameter.KEYWORD_ONLY, default=None,
                                                    annotation=Optional[str]))
                ann[name_] = Optional[str]
            ticket_result = dict[str, Any]
            start.__signature__ = fn_sig.replace(parameters=params, return_annotation=ticket_result)  # type: ignore[attr-defined]
            start.__annotations__ = {**ann, "return": ticket_result}
            self.mcp.tool(name=start.__name__, task=False, auth=source_visible, version=version,
                          tags=kw.get("tags"))(start)
            if not enabled:
                self.mcp.disable(names={tool_name, start.__name__}, components={"tool"}, version=version_spec)

            self._fns[tool_name] = fn
            self._source_access[tool_name] = source_visible
            self._register_ticket_tools()
            return fn

        return deco

    def _register_ticket_tools(self) -> None:
        if self._ticket_tools_registered:
            return
        self._ticket_tools_registered = True

        @self.mcp.tool(name="check_ticket", task=False)
        async def check_ticket(ticket_id: str) -> dict[str, Any]:
            """Check a ticket from start_<tool>. Returns {"status": "pending"|"done"|"failed", "result"?, "error"?}."""
            t = await self._find_ticket(ticket_id)
            if t is None:
                return {"status": "failed", "error": "unknown ticket"}
            if t.status == "pending" and self.is_orphaned(t):
                self._loop = asyncio.get_running_loop()
                ready = self._take_over(t)
                if ready is not None:
                    await asyncio.shield(ready)
                t = await self._find_ticket(ticket_id)
                if t is None:
                    return {"status": "failed", "error": "unknown ticket"}
            return t.check_response()

        @self.mcp.tool(name="cancel_ticket", task=False)
        async def cancel_ticket(ticket_id: str) -> dict[str, Any]:
            """Request cancellation from this worker; only acknowledge it when its task stops."""
            t = await self._find_ticket(ticket_id)
            attempt = self._running.get(ticket_id)
            out = {"ticket_id": ticket_id, "cancelled": False}
            if (t is None or t.status != "pending" or attempt is None
                    or attempt.owner != t.owner or attempt.task is None or attempt.task.done()):
                return out
            if not attempt.cancel_requested:
                attempt.cancel_requested = True
                if attempt.entered:
                    attempt.task.cancel()
            await asyncio.wait({attempt.task}, timeout=0.25)
            t = await self._find_ticket(ticket_id)
            out["cancelled"] = bool(t and t.status == "failed" and t.error == "cancelled")
            if t and t.status == "pending":
                out["cancellation_requested"] = True
            return out

    async def _find_ticket(self, ticket_id: str) -> Ticket | None:
        try:
            return await self._visible_ticket(ticket_id)
        except AuthorizationError:
            return None

    def run_in_background(self, t: Ticket, coro: Coroutine[Any, Any, Any]) -> None:
        """Hand off one unstarted coroutine before the recover hook returns."""
        if not inspect.iscoroutine(coro) or inspect.getcoroutinestate(coro) != inspect.CORO_CREATED:
            raise TypeError("run_in_background requires an unstarted coroutine")
        handoff = _RECOVERY.get()
        if handoff is None or not handoff.open or handoff.parkable is not self or handoff.ticket is not t or handoff.work is not None:
            if handoff is None or coro is not handoff.work:
                coro.close()
            raise RuntimeError("run_in_background requires one handoff from the active recover hook")
        handoff.work = coro

    def _supervise(self, t: Ticket, work: Callable[[], Awaitable[Any]], *,
                   observed: Ticket | None = None, ready: asyncio.Future[None] | None = None) -> None:
        assert t.owner is not None
        attempt = _Attempt(t.owner)

        async def run() -> None:
            # A cancellation during a claim may not interrupt SQLite. Do not
            # cancel a claiming task through cancel_ticket until it owns the row.
            if observed is not None and not await asyncio.to_thread(self.store.claim, observed, attempt.owner):
                return
            attempt.entered = True
            lease = _FINISH_LEASE.set((self.store, t.id, attempt.owner))
            token = _CURRENT_TICKET.set(t)
            try:
                if attempt.cancel_requested:
                    raise asyncio.CancelledError
                result = await work()
            except asyncio.CancelledError:
                attempt.entered = False
                await asyncio.to_thread(self.store.finish, t.id, status="failed", error="cancelled",
                                        owner=attempt.owner)
                raise
            except Exception as e:
                attempt.entered = False
                prefix = "recover failed: " if observed is not None else ""
                await asyncio.to_thread(self.store.finish, t.id, status="failed",
                                        error=f"{prefix}{type(e).__name__}: {e}", owner=attempt.owner)
            else:
                # Once the awaitable has finished, commit that outcome even if a
                # cancellation is now requested. Fencing still guards the write.
                attempt.entered = False
                try:
                    await asyncio.to_thread(self.store.finish, t.id, status="done", result=result,
                                            owner=attempt.owner)
                except (TypeError, ValueError):
                    await asyncio.to_thread(self.store.finish, t.id, status="failed",
                                            error="tool returned an invalid ticket result", owner=attempt.owner)
            finally:
                _CURRENT_TICKET.reset(token)
                _FINISH_LEASE.reset(lease)

        def cleanup(task: asyncio.Task[None]) -> None:
            if self._running.get(t.id) is attempt:
                del self._running[t.id]
            if ready is not None and not ready.done():
                ready.set_result(None)
            if not task.cancelled() and task.exception() is not None:
                log.error("ticket %s supervisor failed", t.id, exc_info=task.exception())

        self._running[t.id] = attempt
        attempt.task = asyncio.create_task(run())
        attempt.task.add_done_callback(cleanup)
        self._ensure_heartbeat()

    def _ensure_heartbeat(self) -> None:
        if self._heartbeat_task is None or self._heartbeat_task.done():
            self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())

    async def _heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(self.heartbeat_s)
            if not self._running:
                return
            owners: dict[str, list[str]] = {}
            for ticket_id, attempt in self._running.items():
                owners.setdefault(attempt.owner, []).append(ticket_id)
            for owner, ids in owners.items():
                try:
                    await asyncio.to_thread(self.store.heartbeat, ids, owner)
                except Exception:
                    log.exception("ticket heartbeat failed")
            if self.callbacks is not None:
                try:
                    await asyncio.to_thread(self.store.expire_callbacks)
                except Exception:
                    log.exception("could not expire old ticket callback credentials")

    def is_orphaned(self, t: Ticket) -> bool:
        """A pending ticket nobody is working on: not ours, and its owner is provably dead or silent too long."""
        if t.id in self._running:
            return False
        if t.owner == self.owner or (t.owner is not None and t.owner.startswith(self.owner + ".")):
            return True  # this instance no longer supervises its lease
        liveness = owner_liveness(t.owner)
        if liveness == "alive":
            return False  # same host, PID exists: never steal, however stale the heartbeat (sleep, blocked loop)
        if liveness == "dead":
            return True
        hb = t.heartbeat_at if t.heartbeat_at is not None else t.created_at
        return (time.time() - hb) > self.stale_after_s

    def _take_over(self, t: Ticket) -> asyncio.Future[None] | None:
        if t.id in self._running:
            return None
        claimed = replace(t, owner=f"{self.owner}.{secrets.token_hex(16)}", heartbeat_at=time.time())
        ready = asyncio.get_running_loop().create_future()

        async def recover() -> Any:
            if self.recover is not None:
                ready.set_result(None)
                handoff = _Handoff(self, claimed)
                context = _RECOVERY.set(handoff)
                try:
                    await self.recover(claimed, self)
                    if handoff.work is None:
                        current = await asyncio.to_thread(self.store.get, claimed.id)
                        if current is not None and current.status == "pending" and current.owner == claimed.owner:
                            raise RuntimeError("recover hook returned without finishing or handing off the ticket")
                        return None
                    handoff.open = False
                    # A hook must not finish the ticket and also resume work.
                    current = await asyncio.to_thread(self.store.get, claimed.id)
                    if current is not None and current.status == "pending" and current.owner == claimed.owner:
                        work, handoff.work = handoff.work, None
                        return await work
                    return None
                finally:
                    handoff.open = False
                    _RECOVERY.reset(context)
                    if inspect.iscoroutine(handoff.work):
                        handoff.work.close()
            if self.rerun_on_restart and t.tool in self._fns and t.replayable:
                if not await self._source_access[t.tool](None):
                    raise AuthorizationError("original tool unavailable for replay")
                fn = self._fns[t.tool]
                signature = inspect.signature(fn)
                if t.args.keys() != signature.parameters.keys():
                    raise RuntimeError("stored arguments do not match the current tool signature")
                stored = inspect.BoundArguments(signature, t.args)
                rebound = signature.bind(*stored.args, **stored.kwargs)
                ready.set_result(None)
                return await fn(*rebound.args, **rebound.kwargs)
            if self.rerun_on_restart and not t.replayable:
                raise RuntimeError("stored arguments are not replayable; configure a recovery hook")
            raise RuntimeError("the server process working on this ticket stopped, and no recovery is configured")

        self._supervise(claimed, recover, observed=t, ready=ready)
        return ready
