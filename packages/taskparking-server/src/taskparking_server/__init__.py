"""Expose durable MCP tickets for managed coroutines or externally completed work.

Both Parkable styles share a store, one check/cancel pair, ticket.finished
Events and signed callbacks. Managed tools also expose a direct MCP tool
that supports native Tasks. External tools do not wait for the work in MCP.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import hashlib
import inspect
import ipaddress
import logging
import math
import os
import secrets
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from importlib.metadata import version
from pathlib import Path
from typing import Any, Awaitable, Callable, Coroutine, Optional, Protocol

from fastmcp.exceptions import AuthorizationError
from fastmcp.server.auth import AccessToken
from fastmcp.server.dependencies import get_access_token, get_http_request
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
from taskparking_server.store import Delivery, LeasedTicketStore, NewTicket, TerminalStatus, Ticket, TicketStore, check_extra
from taskparking_server.tickets import MemoryTicketStore, SQLiteTicketStore, _json_value, lease_is_orphaned, make_owner_id

__all__ = ["Parkable", "Ticket", "TicketStore", "LeasedTicketStore", "SQLiteTicketStore", "MemoryTicketStore",
           "NewTicket", "NewTicketContext", "CallbackTarget", "Delivery", "is_watcher", "require_noninteractive",
           "NonInteractiveError", "current_ticket", "CallbackPolicy", "CallbackRejected", "LOCAL_DEV", "STRICT",
           "send_ticket_callback", "FinishedTicket", "FinishedTickets", "add_ticket_events", "read_ticket_finished"]
__version__ = version("taskparking-server")

log = logging.getLogger("taskparking_server")


_CURRENT_TICKET: contextvars.ContextVar["Ticket | None"] = contextvars.ContextVar("taskparking_ticket", default=None)
_ACTIVE_LEASE: contextvars.ContextVar[tuple["Parkable", str, str] | None] = contextvars.ContextVar(
    "ticket_finish_lease", default=None,
)


def _finished_outcome(finished: dict[str, Any] | None) -> dict[str, Any] | None:
    if finished is None:
        return None
    if not isinstance(finished, dict) or set(finished) not in ({"result"}, {"error"}):
        raise ValueError('finished must be {"result": ...} or {"error": "..."}')
    if "error" in finished and (not isinstance(finished["error"], str) or not finished["error"]):
        raise ValueError("finished error must be a non-empty string")
    return finished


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
Extra = Callable[[Ticket], dict[str, Any]]
Cancel = Callable[[Ticket], Awaitable[bool | None]]


class _Create(Protocol):
    async def __call__(self, record: NewTicket, *, max_pending: int | None = None) -> Ticket: ...


@dataclass(frozen=True)
class CallbackTarget:
    """A callback destination: the URL and optional Standard Webhooks secret."""

    url: str
    secret: str | None = None


class NewTicketContext:
    """Create the ticket, optionally alongside application rows in your own transaction."""

    def __init__(self, record: NewTicket, create: _Create, max_pending: int | None, *,
                 policy: CallbackPolicy | None = None,
                 finish: Callable[..., Awaitable[Ticket]] | None = None) -> None:
        self.record = record
        self._caller = record
        self._create = create
        self._max_pending = max_pending
        self._policy = policy
        self._finish = finish
        self._started = False
        self._ticket: Ticket | None = None

    @property
    def id(self) -> str:
        return self.record.id

    @property
    def callback(self) -> CallbackTarget | None:
        """The callback the caller supplied on the start call, if any."""
        if self._caller.callback_url is None:
            return None
        return CallbackTarget(self._caller.callback_url, self._caller.callback_secret)

    async def create(self, creator: _Create | None = None, *, callback: CallbackTarget | None = None,
                     finished: dict[str, Any] | None = None) -> Ticket:
        """Call once. A custom creator must return after committing the prepared ticket.

        callback replaces the caller-supplied destination and is checked with the same
        CallbackPolicy. finished creates the ticket, then settles it: {"result": ...}
        for done, or {"error": "..."} for failed.
        """
        if self._started:
            raise RuntimeError("the ticket has already been submitted for creation")
        outcome = _finished_outcome(finished)
        if callback is not None:
            if not isinstance(callback, CallbackTarget):
                raise TypeError("callback must be a CallbackTarget")
            if self._policy is None:
                raise CallbackRejected("callbacks are disabled")
            check_callback(callback.url, callback.secret, self._policy)
            self.record = replace(self.record, callback_url=callback.url, callback_secret=callback.secret)
        self._started = True
        result = await (creator if creator is not None else self._create)(self.record, max_pending=self._max_pending)
        if (result.id, result.style, result.principal, result.tool, result.callback_url, result.callback_secret) != (
            self.record.id, self.record.style, self.record.principal, self.record.tool,
            self.record.callback_url, self.record.callback_secret
        ):
            raise ValueError("the custom creator must insert and return the prepared ticket")
        if outcome is not None:
            if self._finish is None:
                raise RuntimeError("this ticket context cannot finish a ticket")
            result = await self._finish(result.id, **outcome)
        self._ticket = result
        return result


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
        task = asyncio.create_task(self.parkable._delivery_loop())
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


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
        store: TicketStore | None = None,
        check_name: str = "check_ticket",
        cancel_name: str = "cancel_ticket",
        auto_deliver: bool = True,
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
                           http://127.0.0.1 for local testing; allowed_origins exempts exact origins).
                           None: no callback arguments.
        ticket_principal:  required for authenticated ticket use. Map a verified FastMCP AccessToken to
                           a stable, provider-namespaced owner key, or None to deny. Without it only
                           trusted unauthenticated local callers may use tickets.
        store:             use an application-owned async store instead of the default SQLite store.
        check_name / cancel_name: tool names shared by all ticket styles.
        auto_deliver:      run the callback outbox worker in the MCP server lifespan.
        max_pending_tickets: optional store-wide admission limit for ticket starts (not direct MCP calls).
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
        if not check_name or not cancel_name or check_name == cancel_name:
            raise ValueError("check and cancel tools need distinct nonempty names")
        self.check_name, self.cancel_name = check_name, cancel_name
        self._names = {check_name, cancel_name}
        name = getattr(mcp, "name", "mcp-server")
        if store is not None and store_path is not None:
            raise ValueError("pass store or store_path, not both")
        self.store = store if store is not None else SQLiteTicketStore(
            store_path if store_path is not None else Path.home() / f".{name.lower().replace(' ', '-')}" / "tickets.sqlite"
        )
        self.recover = recover
        self.rerun_on_restart = rerun_on_restart
        self._fns: dict[str, Callable[..., Awaitable[Any]]] = {}
        self._source_access: dict[str, Callable[[Any], Awaitable[bool]]] = {}
        self._extras: dict[str, Extra] = {}
        self._cancel_hooks: dict[str, Cancel] = {}
        self._tools: set[str] = set()
        self._running: dict[str, _Attempt] = {}
        self._ticket_tools_registered = False
        self.owner = make_owner_id()
        self.heartbeat_s = heartbeat_s
        self.stale_after_s = stale_after_s
        self._heartbeat_task: asyncio.Task[Any] | None = None
        self.callbacks = callbacks
        self._delivery_lock = asyncio.Lock()
        self._delivery_wake = asyncio.Event()
        self.tasks_enabled = tasks is not False
        if tasks is not False:
            mcp.add_extension(TasksExtension() if tasks is True else tasks)
        self.events_ext: EventsExtension | None = None
        if events is not False:
            ext = EventsExtension() if events is True else events
            mcp.add_extension(ext)
            add_ticket_events(ext, self.store, lookup=self._visible_ticket, scoped=self.ticket_principal is not None)
            self.events_ext = ext
        if callbacks is not None:
            self._callback_slots = threading.BoundedSemaphore(callbacks.max_in_flight)
            if auto_deliver:
                mcp.add_extension(_CallbackLifecycle(self))

    def _principal(self) -> str | None:
        token = get_access_token()
        if self.ticket_principal is None:
            if token is not None or getattr(self.mcp, "auth", None) is not None:
                raise AuthorizationError("Authenticated tickets require an owner resolver")
            try:
                request = get_http_request()
            except RuntimeError:
                return None  # in-process or stdio
            try:
                if request.client and ipaddress.ip_address(request.client.host).is_loopback and not any(
                    header in request.headers for header in ("forwarded", "x-forwarded-for", "x-forwarded-host")
                ):
                    return None
            except ValueError:
                pass
            raise AuthorizationError("Unauthenticated tickets are local-only")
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
        t = await self.store.get(ticket_id)
        return t if t is not None and t.principal == principal else None

    async def deliver_pending(self, *, limit: int | None = None) -> int:
        """Send one bounded batch from the callback outbox. Return the number claimed."""
        policy = self.callbacks
        if policy is None or not policy.retry_delays:
            return 0
        async with self._delivery_lock:
            jobs = await self.store.claim_deliveries(
                now=time.time(), lease_s=policy.timeout_s + 5,
                limit=policy.max_in_flight if limit is None else min(limit, policy.max_in_flight),
            )
            async with asyncio.TaskGroup() as group:
                for job in jobs:
                    group.create_task(self._deliver_one(job, policy))
            return len(jobs)

    async def _deliver_one(self, job: Delivery, policy: CallbackPolicy) -> None:
        t = job.ticket
        assert t.callback_url is not None
        report = await send_ticket_callback(
            t.callback_url, t.callback_secret, t.check_response(), t.updated_at,
            replace(policy, retry_delays=(0.0,)), webhook_id=job.webhook_id, _attempts=self._callback_slots,
        )
        retry_at = None
        if report.get("retryable") and job.attempt < len(policy.retry_delays):
            retry_at = time.time() + policy.retry_delays[job.attempt]
        delivered = report["delivered"]
        await self.store.settle_delivery(job, delivered=delivered, retry_at=retry_at)
        if not delivered and retry_at is None:
            log.warning("callback for ticket %s not delivered: %s", t.id, report.get("error"))

    async def _delivery_loop(self) -> None:
        while True:
            self._delivery_wake.clear()
            try:
                if await self.deliver_pending():
                    # Bound the polling rate even for a continuously busy outbox.
                    await asyncio.sleep(0.05)
                    continue
            except Exception:
                log.exception("ticket outbox delivery failed")
            try:
                await asyncio.wait_for(self._delivery_wake.wait(), timeout=0.5)
            except TimeoutError:
                pass

    def tool(self, name: str | None = None, poll_interval_s: float = 5.0, description: str | None = None, *,
             start_name: str | None = None, extra: Extra | None = None, eta_s: float | None = None,
             hint: str | None = None, **tool_kwargs: Any):
        """Register a direct tool and a start tool that runs managed ticket work."""
        if not isinstance(self.store, LeasedTicketStore):
            raise TypeError("managed tools require a ticket store with lease support")
        return self._declare(True, name, start_name, poll_interval_s, description, extra, None, eta_s, hint, tool_kwargs)

    def external(self, name: str | None = None, poll_interval_s: float = 5.0, description: str | None = None, *,
                 start_name: str | None = None, on_cancel: Cancel | None = None, extra: Extra | None = None,
                 eta_s: float | None = None, hint: str | None = None, **tool_kwargs: Any):
        """Register a ticket start tool whose work is completed by the application."""
        if "task" in tool_kwargs:
            raise TypeError("external tools are ticket tools, not native MCP Tasks")
        return self._declare(False, name, start_name, poll_interval_s, description, extra, on_cancel, eta_s, hint,
                             tool_kwargs)

    def _declare(self, managed, name, start_name, poll_interval_s, description, extra, on_cancel, eta_s, hint,
                 tool_kwargs):
        if not math.isfinite(poll_interval_s) or poll_interval_s <= 0:
            raise ValueError("poll_interval_s must be positive and finite")
        if eta_s is not None and (not math.isfinite(eta_s) or eta_s < 0):
            raise ValueError("eta_s must be nonnegative and finite")

        def deco(fn: Callable[..., Awaitable[Any]]):
            if not inspect.iscoroutinefunction(fn):
                raise TypeError("Parkable requires an async function")
            tool_name = name or fn.__name__
            start_tool = start_name or f"start_{tool_name}"
            names = (tool_name, start_tool) if managed else (start_tool,)
            if tool_name in self._tools or len(set(names)) != len(names) or self._names.intersection(names):
                raise ValueError(f"duplicate parkable tool name: {tool_name}, {start_tool}")
            doc = description or (fn.__doc__ or "").strip()
            fn_sig = inspect.signature(fn, eval_str=True)
            if not managed:
                context_param = fn_sig.parameters.get("ticket")
                if context_param is None or context_param.kind != inspect.Parameter.KEYWORD_ONLY:
                    raise TypeError("external tools require a keyword-only 'ticket' context parameter")
                fn_sig = fn_sig.replace(parameters=[p for p in fn_sig.parameters.values() if p.name != "ticket"])

            kw = dict(tool_kwargs)
            enabled = kw.pop("enabled", True)
            if not isinstance(enabled, bool):
                raise TypeError("enabled must be a bool")
            if managed:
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

            own_continuation = "continuation" in fn_sig.parameters  # the tool already uses the name
            # callback arguments only if enabled and the tool doesn't already use the names
            take_callback = self.callbacks is not None and not ({"callback_url", "callback_secret"}
                                                                & set(fn_sig.parameters))

            @functools.wraps(fn)
            async def start(*args: Any, **kwargs: Any) -> dict[str, Any]:
                if managed and not await source_visible(None):
                    raise AuthorizationError("Tool unavailable")
                principal = self._principal()
                continuation = None if own_continuation else kwargs.pop("continuation", None)
                callback_url = kwargs.pop("callback_url", None) if take_callback else None
                callback_secret = kwargs.pop("callback_secret", None) if take_callback else None
                if take_callback:
                    check_callback(callback_url, callback_secret, self.callbacks)  # raises CallbackRejected
                bound = fn_sig.bind(*args, **kwargs)
                bound.apply_defaults()
                record = NewTicket(
                    tool_name, dict(bound.arguments), style="managed" if managed else "external", principal=principal,
                    continuation=continuation, callback_url=callback_url, callback_secret=callback_secret,
                    lease_owner=self.owner if managed else None, replayable=managed and _json_value(bound.arguments),
                )
                interrupted = False

                async def accept() -> Ticket:
                    if not managed:
                        ctx = NewTicketContext(
                            record, self.store.create, self.max_pending_tickets,
                            policy=self.callbacks, finish=self._finish_created,
                        )
                        try:
                            await fn(*bound.args, **bound.kwargs, ticket=ctx)
                        except Exception as e:
                            if ctx._ticket is not None:
                                await self.fail(record.id, error=f"{type(e).__name__}: {e}")
                            raise
                        return ctx._ticket if ctx._ticket is not None else await ctx.create()
                    ticket = await self.store.create(record, max_pending=self.max_pending_tickets)
                    if interrupted:
                        await self._finish_managed(ticket, "failed", error="start interrupted before dispatch")
                    else:
                        self._supervise(ticket, lambda: fn(*bound.args, **bound.kwargs))
                    return ticket

                accepting = asyncio.create_task(accept())
                try:
                    t = await asyncio.shield(accepting)
                    current = await self.store.get(t.id)
                    if current is not None:
                        t = current
                except asyncio.CancelledError:
                    # A pending DB transaction may still commit. For managed
                    # starts, close the row if the worker has not been dispatched.
                    interrupted = True
                    accepting.add_done_callback(_observe_interrupted_start)
                    raise
                out: dict[str, Any] = {"ticket_id": t.id, "status": t.status, "check_tool": self.check_name,
                                       "poll_interval_s": poll_interval_s}
                if t.status == "done":
                    out["result"] = t.result
                elif t.error is not None:
                    out["error"] = t.error
                if continuation is not None:
                    out["continuation"] = t.continuation
                if eta_s is not None:
                    out["eta_s"] = eta_s
                if hint is not None:
                    out["hint"] = hint
                return out

            start.__name__ = start_tool
            start.__qualname__ = start.__name__
            start.__doc__ = (f"Start `{tool_name}` and return a ticket to poll with `{self.check_name}`. "
                             + doc + ("" if own_continuation else
                                      f" Optional `continuation`: any text (≤16 KB) returned verbatim by {self.check_name} "
                                      "and in callbacks, for callers that keep no state of their own.")
                             + ("" if not take_callback else
                                " Optional `callback_url` (https) and `callback_secret` (whsec_...): when the ticket "
                                "finishes, a ticket.finished event (MCP Events webhook format) is POSTed there, "
                                "signed with the secret. TaskParking's park reply gives both as `callback`."))
            # The wrapper's return annotation must not leak fn's; FastMCP builds output schema from it.
            params = list(fn_sig.parameters.values())
            ann = {p.name: p.annotation for p in params if p.annotation is not inspect.Parameter.empty}
            optional_fields = ([] if own_continuation else ["continuation"]) + (["callback_url", "callback_secret"]
                                                                                if take_callback else [])
            at = next((i for i, p in enumerate(params) if p.kind is inspect.Parameter.VAR_KEYWORD), len(params))
            for name_ in reversed(optional_fields):
                params.insert(at, inspect.Parameter(name_, inspect.Parameter.KEYWORD_ONLY, default=None,
                                                    annotation=Optional[str]))
                ann[name_] = Optional[str]
            ticket_result = dict[str, Any]
            start.__signature__ = fn_sig.replace(parameters=params, return_annotation=ticket_result)  # type: ignore[attr-defined]
            start.__annotations__ = {**ann, "return": ticket_result}
            start_kwargs = {"auth": source_visible, "version": version, "tags": kw.get("tags")} if managed else kw
            self.mcp.tool(name=start_tool, task=False, **start_kwargs)(start)
            if not enabled:
                self.mcp.disable(names=set(names), components={"tool"}, version=version_spec)

            if managed:
                self._fns[tool_name] = fn
                self._source_access[tool_name] = source_visible
            if extra is not None:
                self._extras[tool_name] = extra
            if on_cancel is not None:
                self._cancel_hooks[tool_name] = on_cancel
            self._tools.add(tool_name)
            self._names.update(names)
            self._register_ticket_tools()
            return fn

        return deco

    def _register_ticket_tools(self) -> None:
        if self._ticket_tools_registered:
            return
        self._ticket_tools_registered = True

        @self.mcp.tool(name=self.check_name, task=False)
        async def check_ticket(ticket_id: str) -> dict[str, Any]:
            """Check a managed or external ticket. Returns pending, done, or failed."""
            t = await self._find_ticket(ticket_id)
            if t is None:
                return {"status": "failed", "error": "unknown ticket"}
            if self.is_orphaned(t):
                ready = self._take_over(t)
                if ready is not None:
                    await asyncio.shield(ready)
                t = await self._find_ticket(ticket_id)
                if t is None:
                    return {"status": "failed", "error": "unknown ticket"}
            extra = self._extras.get(t.tool)
            if t.status == "pending" and extra is not None:
                return {**check_extra(extra(t)), **t.check_response()}
            return t.check_response()

        @self.mcp.tool(name=self.cancel_name, task=False)
        async def cancel_ticket(ticket_id: str) -> dict[str, Any]:
            """Request cancellation. A ticket is only cancelled once the work has stopped."""
            t = await self._find_ticket(ticket_id)
            out = {"ticket_id": ticket_id, "cancelled": False}
            if t is None or t.status != "pending":
                return out
            if t.style == "external":
                t = await self.store.request_cancel(t.id)
                if t is None or t.status != "pending":
                    return out
                hook = self._cancel_hooks.get(t.tool)
                if hook is not None and await hook(t) is False:
                    current = await self.store.get(t.id)
                    if current is not None and current.status == "pending":
                        out["cancellation_requested"] = True
                    return out
                t = await self._settle(t, "failed", error="cancelled", cancelled=True)
                out["cancelled"] = t.cancelled
                return out
            attempt = self._running.get(ticket_id)
            if (attempt is None or attempt.owner != t.lease_owner or attempt.task is None or attempt.task.done()):
                return out
            if (current := await self.store.request_cancel(t.id)) is None or current.status != "pending":
                return out
            if not attempt.cancel_requested:
                attempt.cancel_requested = True
                if attempt.entered:
                    attempt.task.cancel()
            await asyncio.wait({attempt.task}, timeout=0.25)
            t = await self._find_ticket(ticket_id)
            out["cancelled"] = bool(t and t.cancelled)
            if t and t.status == "pending":
                out["cancellation_requested"] = True
            return out

    async def _find_ticket(self, ticket_id: str) -> Ticket | None:
        try:
            return await self._visible_ticket(ticket_id)
        except AuthorizationError:
            return None

    async def _finish_created(self, ticket_id: str, *, result: Any = None, error: str | None = None) -> Ticket:
        if error is not None:
            return await self.fail(ticket_id, error=error)
        return await self.finish(ticket_id, result=result)

    async def finish(self, ticket_id: str, *, result: Any) -> Ticket:
        """Complete an external ticket, or complete the managed ticket owned by this execution."""
        return await self._finish(ticket_id, "done", result=result)

    async def fail(self, ticket_id: str, *, error: str, cancelled: bool = False) -> Ticket:
        """Fail an external ticket, or fail the managed ticket owned by this execution."""
        return await self._finish(ticket_id, "failed", error=error, cancelled=cancelled)

    async def _finish(self, ticket_id: str, status: TerminalStatus, **outcome: Any) -> Ticket:
        t = await self.store.get(ticket_id)
        if t is None:
            raise KeyError(ticket_id)
        if t.status != "pending":
            return t
        lease = _ACTIVE_LEASE.get()
        if t.style == "managed" and (lease is None or lease[:2] != (self, ticket_id)):
            raise RuntimeError("only the active managed worker can finish its ticket")
        return await self._settle(t, status, lease_owner=lease[2] if t.style == "managed" and lease else None,
                                  **outcome)

    async def _settle(self, t: Ticket, status: TerminalStatus, *, lease_owner: str | None = None,
                      result: Any = None, error: str | None = None, cancelled: bool = False) -> Ticket:
        extra = self._extras.get(t.tool)
        metadata = None
        if extra is not None and t.status == "pending" and t.lease_owner == lease_owner:
            proposed = t.terminal(status, time.time(), 0, result=result, error=error, cancelled=cancelled)
            metadata = check_extra(extra(proposed))
        done = await self.store.finish(t.id, status, result=result, error=error, cancelled=cancelled,
                                       lease_owner=lease_owner, extra=metadata)
        if done.callback_url and done.status != "pending":
            self._delivery_wake.set()
        return done

    async def _finish_managed(self, t: Ticket, status: TerminalStatus, **outcome: Any) -> None:
        try:
            current = await self.store.get(t.id)
            if current is None or current.status != "pending" or current.lease_owner != t.lease_owner:
                return
            t = current
            await self._settle(t, status, lease_owner=t.lease_owner, **outcome)
        except Exception:
            # A broken metadata hook or result encoder must not strand the
            # managed attempt in pending after the coroutine has already exited.
            log.exception("could not record outcome for managed ticket %s", t.id)
            done = await self.store.finish(t.id, "failed", error=outcome.get("error", "invalid ticket result"),
                                           cancelled=outcome.get("cancelled", False), lease_owner=t.lease_owner)
            if done.callback_url:
                self._delivery_wake.set()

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
        assert t.lease_owner is not None and isinstance(self.store, LeasedTicketStore)
        store = self.store
        attempt = _Attempt(t.lease_owner)

        async def run() -> None:
            # A cancellation during a claim may not interrupt SQLite. Do not
            # cancel a claiming task through cancel_ticket until it owns the row.
            if observed is not None and not await store.claim(
                observed, attempt.owner, stale_before=time.time() - self.stale_after_s,
            ):
                return
            attempt.entered = True
            lease = _ACTIVE_LEASE.set((self, t.id, attempt.owner))
            token = _CURRENT_TICKET.set(t)
            try:
                if attempt.cancel_requested:
                    raise asyncio.CancelledError
                result = await work()
            except asyncio.CancelledError:
                attempt.entered = False
                await self._finish_managed(t, "failed", error="cancelled", cancelled=True)
                raise
            except Exception as e:
                attempt.entered = False
                prefix = "recover failed: " if observed is not None else ""
                await self._finish_managed(t, "failed", error=f"{prefix}{type(e).__name__}: {e}")
            else:
                # Once the awaitable has finished, commit that outcome even if a
                # cancellation is now requested. Fencing still guards the write.
                attempt.entered = False
                await self._finish_managed(t, "done", result=result)
            finally:
                _CURRENT_TICKET.reset(token)
                _ACTIVE_LEASE.reset(lease)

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
        assert isinstance(self.store, LeasedTicketStore)
        while True:
            await asyncio.sleep(self.heartbeat_s)
            if not self._running:
                return
            owners: dict[str, list[str]] = {}
            for ticket_id, attempt in self._running.items():
                owners.setdefault(attempt.owner, []).append(ticket_id)
            for owner, ids in owners.items():
                try:
                    await self.store.heartbeat(ids, owner)
                except Exception:
                    log.exception("ticket heartbeat failed")

    def is_orphaned(self, t: Ticket) -> bool:
        """A pending ticket nobody is working on: not ours, and its owner is provably dead or silent too long."""
        return t.id not in self._running and lease_is_orphaned(
            t, stale_before=time.time() - self.stale_after_s, local_owner=self.owner,
        )

    def _take_over(self, t: Ticket) -> asyncio.Future[None] | None:
        if t.id in self._running:
            return None
        claimed = replace(t, lease_owner=f"{self.owner}.{secrets.token_hex(16)}", heartbeat_at=time.time())
        ready = asyncio.get_running_loop().create_future()

        async def recover() -> Any:
            if self.recover is not None:
                ready.set_result(None)
                handoff = _Handoff(self, claimed)
                context = _RECOVERY.set(handoff)
                try:
                    await self.recover(claimed, self)
                    if handoff.work is None:
                        current = await self.store.get(claimed.id)
                        if current is not None and current.status == "pending" and current.lease_owner == claimed.lease_owner:
                            raise RuntimeError("recover hook returned without finishing or handing off the ticket")
                        return None
                    handoff.open = False
                    # A hook must not finish the ticket and also resume work.
                    current = await self.store.get(claimed.id)
                    if current is not None and current.status == "pending" and current.lease_owner == claimed.lease_owner:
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
