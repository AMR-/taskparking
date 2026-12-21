"""The watcher: one tick checks every due park and completes the ones that are ready.

One claimant owns each wake attempt. The result is committed before dispatch,
and a watcher-owned task carries the attempt through its final state.
"""

from __future__ import annotations

import asyncio
import logging
import math
import secrets
import time
from contextlib import asynccontextmanager
from typing import Any

from taskparking import events_adapter, models, tasks_adapter
from taskparking.clock import Clock
from taskparking.models import Parked
from taskparking.store import Store
from taskparking.upstream import (
    NotTaskCapable,
    UpstreamAuthError,
    UpstreamBindingError,
    UpstreamError,
    UpstreamManager,
    UpstreamRoute,
    UpstreamToolError,
)
from taskparking.wakers import Registry, WakeContext, build_prompt
from taskparking.wakers.base import PendingWake

log = logging.getLogger("taskparking.watcher")

MAX_BACKOFF = 300.0
MAX_UPSTREAM_CHECKS = 8
UPSTREAM_TIMEOUT_S = 30.0
UPSTREAM_WAITS = {models.WAIT_TASK, models.WAIT_TICKET, models.WAIT_EVENT}
ANSWER_UNCERTAIN_MESSAGE = (
    "The upstream may already have received the answer. Do not send it again. "
    "Check the task on the upstream directly, or cancel this park."
)
EVENT_TTL_MS = 3_600_000      # suggested lease for an event park's webhook subscription
EVENT_RENEW_MARGIN_S = 300.0  # renew up to this long before the grant ends
# Ticket convention: {"status": "pending"|"done"|"failed", "result": ...}
PENDING_WORDS = {"pending", "working", "running", "in_progress", "queued", "waiting"}
DONE_WORDS = {"done", "completed", "complete", "ok", "success", "succeeded", "finished"}
FAILED_WORDS = {"failed", "error", "cancelled", "canceled", "expired", "no_answer"}


class _WaitDeadlineReached(TimeoutError):
    def __init__(self) -> None:
        super().__init__("park expired while waiting for the upstream")


class Watcher:
    def __init__(self, store: Store, clock: Clock, upstream: UpstreamManager, wakers: Registry,
                 notifier: Any = None, tenants: Any = None, relay_timeout_s: float = 24 * 3600):
        self.store = store
        self.clock = clock
        self.upstream = upstream
        self.wakers = wakers
        self.notifier = notifier      # taskparking.notifier.Notifier (None: no notifications)
        self.tenants = tenants        # taskparking.tenants.Tenants (None: built-in wakers only)
        self.relay_timeout_s = relay_timeout_s
        # In-process task handles (proxy/call path). Lost on daemon restart; rebuilt by task id (tasks_adapter.reattach).
        self.handles: dict[str, Any] = {}
        self._bg: set[asyncio.Task[Any]] = set()
        self._wakes: set[asyncio.Task[dict[str, Any]]] = set()
        self._commands: dict[asyncio.Task[None], PendingWake] = {}
        self._checks: dict[str, asyncio.Task[bool]] = {}
        self._upstream_checks: set[str] = set()
        self._reap: asyncio.Task[list[str]] | None = None
        self._last_relay_sweep = 0.0

    # -- public -------------------------------------------------------------

    def recover_stuck(self) -> int:
        """Recover abandoned attempts on startup of the single active watcher."""
        n = 0
        for p in self.store.stuck_waking():
            if self.store.open_relay_job(p.id, wake_attempt=p.wake_attempt) is not None:
                continue  # a laptop relay still owns this wake; it reports back (or times out)
            if p.wake_started_at is not None:
                n += self._wake_uncertain(p)
            else:
                n += self.store.transition(p.id, models.WAKING, models.WAKE_FAILED,
                                           expected_attempt=p.wake_attempt,
                                           last_error="daemon stopped while this park was being woken")
        if n:
            log.warning("recovered %d park(s) stuck in waking", n)
        return n

    def recover_initializing(self) -> None:
        for p in self.store.initializing_events():
            if self.store.transition(p.id, models.INITIALIZING, models.FAILED, finalized_at=self.clock.now(),
                                     last_error="daemon stopped before the event subscription was ready"):
                self.end_event_subscription_bg(p)

    def recover_answers(self) -> int:
        return self.store.recover_answers(ANSWER_UNCERTAIN_MESSAGE)

    async def tick(self, *, wait_for_checks: bool = True) -> int:
        """Admit bounded upstream checks and run local deadlines independently."""
        now = self.clock.now()
        self.sweep_relay_jobs(now)
        started = []
        for p in self.store.due(now):
            if p.id in self._checks:
                continue
            upstream = p.wait_kind in UPSTREAM_WAITS and not self._deadline_reached(p, now)
            if upstream:
                if len(self._upstream_checks) >= MAX_UPSTREAM_CHECKS:
                    continue
                self._upstream_checks.add(p.id)
            task = asyncio.create_task(self._check_due(p.id))
            self._checks[p.id] = task
            task.add_done_callback(lambda t, pid=p.id: self._check_finished(pid, t))
            started.append(task)
        if self._reap is None or self._reap.done():
            self._reap = asyncio.create_task(self.upstream.reap_idle(time.time()))
            self._reap.add_done_callback(self._reap_finished)
        reap = self._reap
        if not wait_for_checks:
            return 0
        if started:
            await asyncio.wait(started)  # cancellation of a manual tick does not cancel its checks
        await asyncio.shield(reap)
        return sum(t.result() for t in started)

    @staticmethod
    def _reap_finished(task: asyncio.Task[list[str]]) -> None:
        if not task.cancelled() and (exc := task.exception()) is not None:
            log.error("could not reap idle upstreams", exc_info=exc)

    def _check_finished(self, pid: str, task: asyncio.Task[bool]) -> None:
        self._checks.pop(pid, None)
        self._upstream_checks.discard(pid)
        if not task.cancelled() and (exc := task.exception()) is not None:
            log.error("could not save check state for park %s", pid, exc_info=exc)

    async def stop_checks(self) -> None:
        tasks = list(self._checks.values())
        if self._reap is not None:
            tasks.append(self._reap)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _check_due(self, parked_id: str) -> bool:
        p = self.store.get(parked_id)
        if p is None:
            return False
        now = self.clock.now()
        try:
            if self._deadline_reached(p, now) and not self._timer_within_deadline(p):
                return await self._expire(p, now)
            if p.status == models.WAITING and p.next_poll_at <= now:
                if await self._check(p, now):
                    return True
                if p.strict_expiry and self._deadline_reached(p, now := self.clock.now()):
                    return await self._expire(p, now)
        except _WaitDeadlineReached:
            return await self._expire(p, self.clock.now())
        except UpstreamAuthError as e:
            if p.strict_expiry and self._deadline_reached(p, now := self.clock.now()):
                return await self._expire(p, now)
            if self._block(p, str(e)):
                self._notify_bg(self.store.get(p.id) or p, models.BLOCKED_AUTH)
        except UpstreamToolError as e:
            if p.strict_expiry and self._deadline_reached(p, now := self.clock.now()):
                return await self._expire(p, now)
            return await self.complete(p, models.FAILED, {"kind": "upstream_tool_error", "error": str(e)})
        except UpstreamError as e:
            if p.strict_expiry and self._deadline_reached(p, now := self.clock.now()):
                return await self._expire(p, now)
            self._backoff(p, str(e))
        except Exception as e:  # noqa: BLE001 — a bad park must not stop the loop
            log.exception("park %s: unexpected error", p.id)
            self._backoff(p, f"{type(e).__name__}: {e}")
        return False

    @staticmethod
    def _deadline_reached(p: Parked, now: float) -> bool:
        return p.expires_at is not None and now >= p.expires_at

    @asynccontextmanager
    async def upstream_wait(self, p: Parked):
        """Bound upstream I/O, including connection, without bounding wake dispatch."""
        remaining = p.expires_at - self.clock.now() if p.strict_expiry and p.expires_at is not None else math.inf
        if remaining <= 0:
            raise _WaitDeadlineReached
        timeout = asyncio.timeout(min(remaining, UPSTREAM_TIMEOUT_S))
        try:
            async with timeout:
                yield
        except TimeoutError:
            if timeout.expired() and remaining <= UPSTREAM_TIMEOUT_S:
                raise _WaitDeadlineReached from None
            raise
        if p.strict_expiry and self._deadline_reached(p, self.clock.now()):
            raise _WaitDeadlineReached

    @staticmethod
    def _timer_within_deadline(p: Parked) -> bool:
        # A capped timer can be scheduled right up to the cap. Its readiness
        # time is known, even if the watcher processes that tick a little late.
        return (bool(p.strict_expiry) and p.status == models.WAITING
                and p.wait_kind == models.WAIT_TIMER and p.wake_at is not None
                and p.expires_at is not None and p.wake_at <= p.expires_at)

    def claim_expiration(self, p: Parked, now: float) -> asyncio.Task[dict[str, Any]] | None:
        if p.status not in models.ACTIVE or p.status == models.INITIALIZING:
            return None
        wake = self.claim_completion(p, models.EXPIRED, p.expiry_result(now), from_status=p.status)
        if wake is not None and p.wait_kind == models.WAIT_EVENT:
            self.end_event_subscription_bg(p)
        return wake

    async def _expire(self, p: Parked, now: float) -> bool:
        if p.strict_expiry and (
            p.status in (models.ANSWERING, models.ANSWER_UNCERTAIN)
            or (p.needs_input and p.status != models.INPUT_REQUIRED)
        ):
            # Input may already have reached the agent (or the answer the server).
            # End the wait without another delivery.
            if not self.store.expire_deferred_input(p, now, p.expiry_result(now)):
                return False
            self.handles.pop(p.id, None)
            self._notify_bg(self.store.get(p.id) or p, models.EXPIRED)
            return True
        wake = self.claim_expiration(p, now)
        if wake is None:
            return False
        await self._await_wake(p.id, wake)
        return True

    # -- notifications -------------------------------------------------------------

    def _notify_bg(self, p: Parked, event: str) -> None:
        """Notify in the background: a slow Slack or mail route must never hold up a wake, and a
        caller's timeout (the webhook receiver's, say) must never cut a notification short."""
        if self.notifier is None:
            return
        t = asyncio.create_task(self.notifier.notify(p, event))
        self._bg.add(t)
        t.add_done_callback(self._bg.discard)

    async def drain(self, timeout: float | None = None) -> None:
        """Wait for wakes and the notifications they schedule."""
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout
        while self._wakes or self._bg:
            remaining = None if deadline is None else max(0, deadline - loop.time())
            _, pending = await asyncio.wait(self._wakes | self._bg, timeout=remaining)
            if pending:
                break

    async def stop_wakes(self, timeout: float = 10.0) -> None:
        """Give dispatches a chance to finish before shutting down dependencies."""
        if self._wakes:
            _, pending = await asyncio.wait(self._wakes, timeout=timeout)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    async def stop_commands(self) -> None:
        """Stop locally supervised wakes before closing the store."""
        tasks = dict(self._commands)
        for pending in tasks.values():
            pending.completion.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # -- relay wakes (hosted) -------------------------------------------------------

    def report_relay_job(self, job_id: str, tenant: str, user_id: str, ok: bool, report: Any) -> dict[str, Any]:
        settled = self.store.report_relay_job(job_id, tenant, user_id, ok, report, self.clock.now())
        if settled is None:
            raise KeyError(f"no matching relay report or open job {job_id!r}")
        if settled.updated_park is not None:
            self._after_relay_settlement(settled.updated_park, settled.expired_input)
        return {"job": job_id, "closed": True, "park_updated": bool(settled.job["report_park_updated"])}

    def _after_relay_settlement(self, p: Parked, expired_input: bool) -> None:
        if expired_input:
            self.handles.pop(p.id, None)
            self._notify_bg(p, models.EXPIRED)
        elif p.status == models.WAKE_FAILED:
            self._notify_bg(p, models.WAKE_FAILED)

    def sweep_relay_jobs(self, now: float, every_s: float = 60.0) -> int:
        """Relay jobs nobody completed in time: wakes go to wake_failed (result kept)."""
        if now - self._last_relay_sweep < every_s:
            return 0
        n = 0
        for job in self.store.overdue_relay_jobs(now - self.relay_timeout_s):
            settled = self.store.timeout_relay_job(job["id"], now, self.relay_timeout_s)
            if settled is None:
                continue
            n += 1
            if settled.updated_park is not None:
                self._after_relay_settlement(settled.updated_park, settled.expired_input)
        self._last_relay_sweep = now
        return n

    async def complete(self, p: Parked, outcome: str, result: Any = None, final: str | None = None,
                       from_status: str | list[str] = models.WAITING) -> bool:
        """Claim a result and wait for dispatch without transferring ownership to the caller."""
        task = self.claim_completion(p, outcome, result, final, from_status)
        if task is None:
            return False
        await self._await_wake(p.id, task)
        return True

    async def _await_wake(self, parked_id: str, wake: asyncio.Task[dict[str, Any]]) -> None:
        if self._checks.get(parked_id) is asyncio.current_task():
            self._upstream_checks.discard(parked_id)  # dispatch no longer needs an upstream check slot
        await asyncio.shield(wake)

    def claim_completion(self, p: Parked, outcome: str, result: Any = None, final: str | None = None,
                         from_status: str | list[str] = models.WAITING) -> asyncio.Task[dict[str, Any]] | None:
        """Commit the result and schedule the dispatch before acknowledging an incoming delivery."""
        final = final or (outcome if outcome in models.TERMINAL else models.DONE)
        before_expiry = None
        if p.strict_expiry and outcome != models.EXPIRED and not self._timer_within_deadline(p):
            before_expiry = self.clock.now()
        fresh = self._claim_wake(p.id, from_status, result=result, outcome=final,
                                 wake_event=secrets.token_hex(16), before_expiry=before_expiry)
        if fresh is None:
            return None
        if final != models.INPUT_REQUIRED:
            self.handles.pop(p.id, None)  # input_required: keep the handle; polling resumes after answer()
        return self._start_wake(fresh, outcome, final)

    def _claim_wake(self, parked_id: str, from_status: str | list[str], **fields: Any) -> Parked | None:
        with self.store.transaction():
            if not self.store.transition(parked_id, from_status, models.WAKING, last_error=None,
                                         wake_attempt=secrets.token_hex(16), wake_started_at=None, **fields):
                return None
            fresh = self.store.get(parked_id)
            if fresh is None:
                raise RuntimeError(f"park {parked_id} disappeared during its wake claim")
            return fresh

    def upstream_for(self, p: Parked) -> UpstreamRoute:
        """Verify the binding before using any client or cached Tasks handle."""
        name = p.upstream_server
        if not name:
            raise UpstreamBindingError("park has no upstream server")
        scope = "local" if (p.tenant, p.user_id) == (models.LOCAL_TENANT, models.LOCAL_USER) else "hosted"
        legacy = p.upstream_binding is None and p.upstream_scope is None and p.upstream_cwd is None
        cwd = p.cwd if legacy else p.upstream_cwd
        error = f"upstream {name!r} binding changed or is no longer available in the recorded scope"
        if not legacy and p.upstream_scope != scope:
            raise UpstreamBindingError(error)
        try:
            route = self.upstream.bind(name, cwd=cwd, scope=scope)
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
            raise UpstreamBindingError(error) from None
        if not legacy:
            if route.binding != p.upstream_binding:
                raise UpstreamBindingError(error)
        elif route.available:
            if not self.store.pin_upstream_binding(p.id, route.scope, route.cwd, route.binding):
                current = self.store.get(p.id)
                # Account purge can pass a deleted park snapshot for upstream cleanup.
                if current is not None and current.upstream_binding != route.binding:
                    raise UpstreamBindingError(error)
        elif scope == "hosted":
            raise UpstreamBindingError(error)
        return route

    async def answer(self, parked_id: str, responses: dict[str, Any]) -> dict[str, Any]:
        """Claim this input round before sending one tasks/update."""
        p = self.store.get(parked_id)
        if p is None:
            raise KeyError(parked_id)
        if p.status in (models.ANSWERING, models.ANSWER_UNCERTAIN):
            await self._reject_expired_input(p)
            return self._answer_state(p.id)
        if not p.needs_input:
            raise RuntimeError(f"{parked_id} is {p.status}, not input_required")
        await self._reject_expired_input(p)
        if p.wait_kind != models.WAIT_TASK or not (p.upstream_server and p.upstream_task_id):
            raise RuntimeError(f"{parked_id} is not an upstream task park")
        if not isinstance(responses, dict) or not responses:
            raise ValueError("answer must supply a non-empty object keyed by input request")
        requests = p.result.get("input_requests") if isinstance(p.result, dict) else None
        if isinstance(requests, dict) and requests:
            unknown = responses.keys() - requests.keys()
            if unknown:
                raise ValueError(f"answer must use keys from result.input_requests: {sorted(requests)}")
        claimed = False
        route = self.upstream_for(p)
        try:
            async with self.upstream_wait(p), self.upstream.operation(route) as client:
                # Binding, connection, and local request validation cannot have sent an answer.
                send = tasks_adapter.prepare_answer(client, p.upstream_task_id, responses)
                now = self.clock.now()
                claimed = self.store.transition(p.id, models.ANSWERABLE, models.ANSWERING,
                                                expected_attempt=p.wake_attempt, last_error=None,
                                                before_expiry=now if p.strict_expiry else None)
                if not claimed:
                    await self._reject_expired_input(p)
                    return self._answer_state(p.id)
                await send()
            now = self.clock.now()
            if not self.store.transition(
                p.id, models.ANSWERING, models.WAITING, expected_attempt=p.wake_attempt,
                result=None, outcome=None, last_error=None, finalized_at=None,
                next_poll_at=max(now + p.poll_interval_s, p.next_poll_at), attempts=0,
                before_expiry=now if p.strict_expiry else None,
            ):
                await self._reject_expired_input(p)
                return self._answer_state(p.id)
        except _WaitDeadlineReached:
            await self._reject_expired_input(p)
            return self._answer_state(p.id)
        except asyncio.CancelledError:
            if claimed:
                self._mark_answer_uncertain(p)
            raise
        except Exception as e:
            if not claimed:
                raise
            await self._reject_expired_input(p)
            log.warning("park %s: tasks/update was not confirmed (%s)", p.id, type(e).__name__)
            self._mark_answer_uncertain(p)
            return self._answer_state(p.id)
        return {"parked_id": p.id, "status": models.WAITING,
                "next": "Answer delivered. Stop; you will be woken again when the task finishes."}

    def _mark_answer_uncertain(self, p: Parked) -> None:
        self.store.transition(p.id, models.ANSWERING, models.ANSWER_UNCERTAIN,
                              expected_attempt=p.wake_attempt, last_error=ANSWER_UNCERTAIN_MESSAGE)

    def _answer_state(self, parked_id: str) -> dict[str, Any]:
        current = self.store.get(parked_id)
        status = current.status if current else None
        out = {"parked_id": parked_id, "status": status}
        if status == models.ANSWERING:
            out["next"] = "An answer is already being sent. Use resume to check its status; do not resend it."
        elif status == models.ANSWER_UNCERTAIN:
            out["next"] = ANSWER_UNCERTAIN_MESSAGE
        return out

    async def _reject_expired_input(self, p: Parked) -> None:
        if p.strict_expiry:
            p = self.store.get(p.id) or p
            if self._deadline_reached(p, now := self.clock.now()):
                if p.needs_input or p.status in (models.ANSWERING, models.ANSWER_UNCERTAIN):
                    await self._expire(p, now)
                raise ValueError(f"{p.id} has expired; the upstream wait cannot continue")

    async def retry_wake(self, parked_id: str) -> dict[str, Any]:
        p = self.store.get(parked_id)
        if p is None:
            raise KeyError(parked_id)
        if p.needs_input:
            await self._reject_expired_input(p)
        claimed = self._claim_wake(p.id, models.WAKE_FAILED,
                                   before_expiry=self.clock.now() if p.strict_expiry and p.needs_input else None)
        if claimed is None:
            if p.needs_input:
                await self._reject_expired_input(p)
            raise RuntimeError(f"{parked_id} is {p.status}, not wake_failed")
        final = claimed.outcome or (models.DONE if claimed.result is not None else models.FAILED)
        shown = final if final != models.INPUT_REQUIRED else models.INPUT_REQUIRED
        # A person asked for this retry; tell them only if it fails again.
        return await asyncio.shield(self._start_wake(claimed, shown, final, notify_success=False))

    async def cancel(self, parked_id: str) -> Parked:
        """Cancel an active wait, without trying to undo a wake already claimed."""
        p = self.store.get(parked_id)
        if p is None:
            raise KeyError(parked_id)
        # Claim cancellation before awaiting the upstream. Otherwise a watcher
        # can claim the wake while the cancellation request is in flight.
        changed = self.store.transition(p.id, list(models.ACTIVE), models.CANCELLED, finalized_at=self.clock.now())
        if changed:
            if p.wait_kind == models.WAIT_EVENT and p.status != models.INITIALIZING:
                self.end_event_subscription_bg(p)
            await self.cancel_upstream_task(p, forget=True)
        fresh = self.store.get(parked_id)
        if fresh is None:
            raise KeyError(parked_id)
        if changed:
            self._notify_bg(fresh, models.CANCELLED)  # only if "cancelled" is in [notify].on
        return fresh

    async def cancel_upstream_task(self, p: Parked, *, forget: bool = False) -> None:
        handle = self.handles.pop(p.id, None) if forget else self.handles.get(p.id)
        if p.wait_kind == models.WAIT_TASK and p.status in models.ACTIVE and p.upstream_task_id:
            try:
                route = self.upstream_for(p)
                async with asyncio.timeout(UPSTREAM_TIMEOUT_S):
                    if handle is not None and not isinstance(handle, tasks_adapter.TaskRef):
                        await tasks_adapter.cancel(handle)
                    else:
                        async with self.upstream.operation(route) as client:
                            ref = await tasks_adapter.reattach(client, p.upstream_task_id)
                            await tasks_adapter.cancel(ref)  # cooperative; the park is cancelled regardless
            except Exception as e:  # noqa: BLE001
                log.warning("cancel upstream task for %s failed: %s", p.id, e)

    # -- event parks (MCP Events) ------------------------------------------------------

    @staticmethod
    def event_renew_at(refresh_before: float | None, now: float) -> float:
        """When to renew a webhook subscription: a little before its grant ends (none: check hourly)."""
        if refresh_before is None:
            return now + 3600
        return max(now + 1.0, refresh_before - max(30.0, min(EVENT_RENEW_MARGIN_S, (refresh_before - now) / 5)))

    def end_event_subscription_bg(self, p: Parked) -> None:
        """Unsubscribe a webhook event park in the background (best effort: an unrenewed
        subscription lapses at its TTL anyway)."""
        t = asyncio.create_task(self.end_event_subscription(p))
        self._bg.add(t)
        t.add_done_callback(self._bg.discard)

    async def end_event_subscription(self, p: Parked) -> None:
        args = p.check_args or {}
        if args.get("delivery") != "webhook" or not args.get("webhook_url") or not p.upstream_server:
            return
        try:
            async with asyncio.timeout(UPSTREAM_TIMEOUT_S), self.upstream.operation(self.upstream_for(p)) as client:
                await events_adapter.unsubscribe_webhook(client, p.check_tool or "", args.get("arguments"),
                                                         args["webhook_url"])
        except Exception as e:  # noqa: BLE001
            log.info("park %s: unsubscribe failed (%s); it lapses at its TTL", p.id, type(e).__name__)

    async def _check_event(self, p: Parked) -> bool:
        assert p.upstream_server and p.check_tool
        args = dict(p.check_args or {})
        if args.get("delivery") == "webhook":
            # Deliveries complete the park through the webhook receiver; here we only renew.
            async with self.upstream_wait(p), self.upstream.operation(self.upstream_for(p)) as client:
                sub = await events_adapter.subscribe_webhook(
                    client, p.check_tool, args.get("arguments"), args["webhook_url"], p.webhook_secret or "",
                    args.get("cursor"), EVENT_TTL_MS)
            # A signed gap can arrive while a renewal is in flight.
            current = self.store.get(p.id)
            recent = current.check_args if current else {}
            cursor = args.get("cursor")
            if recent.get("cursor") != cursor:
                cursor = recent.get("cursor")
            elif sub.cursor is not None:
                cursor = sub.cursor
            args.update(refresh_before=sub.refresh_before, subscription_id=sub.id,
                        cursor=cursor)
            if sub.truncated or recent.get("truncated"):
                args["truncated"] = True
            if not self.store.transition(p.id, models.WAITING, models.WAITING, check_args=args,
                                         attempts=0, last_error=None,
                                         next_poll_at=self.event_renew_at(sub.refresh_before, self.clock.now())):
                self.end_event_subscription_bg(p)  # deleted, cancelled or completed while awaiting renewal
            return False
        async with self.upstream_wait(p), self.upstream.operation(self.upstream_for(p)) as client:
            res = await events_adapter.poll(client, p.check_tool, args.get("arguments"), args.get("cursor"),
                                            max_events=1)
        if res.events:
            event = events_adapter.event_result(res.events[0], truncated=args.get("truncated") or res.truncated)
            return await self.complete(p, models.DONE, event)
        args["cursor"] = res.cursor
        if res.truncated:
            args["truncated"] = True
        self._schedule(p, at_least=res.next_poll_s, check_args=args)
        return False

    # -- internals ----------------------------------------------------------

    def _waker_for(self, p: Parked) -> Any:
        settings = None
        if not self.wakers.has(p.waker) and self.tenants is not None:
            try:
                settings = self.tenants.get(p.tenant, p.user_id)
            except Exception as e:  # noqa: BLE001
                log.error("park %s: tenant settings for %r unreadable: %s", p.id, p.tenant, e)
        if p.wake_destination is not None:
            current = self.wakers.builtin_binding(p.waker, self.store)
            if current is None and settings is not None:
                current = settings.target_binding(p.waker, self.store)
            if current != p.wake_destination:
                raise RuntimeError("wake destination changed or was removed; use resume to retrieve the result")
        # Compare and dispatch using the same scoped settings snapshot.
        return self.wakers.resolve(p.waker, settings.targets if settings is not None else None)

    def _start_wake(self, p: Parked, outcome: str, final: str,
                    notify_success: bool = True) -> asyncio.Task[dict[str, Any]]:
        task = asyncio.create_task(self._wake(p, outcome, final, notify_success))
        self._wakes.add(task)

        def finished(t: asyncio.Task[dict[str, Any]]) -> None:
            self._wakes.discard(t)
            if not t.cancelled() and (exc := t.exception()) is not None:
                log.error("could not save wake state for park %s", p.id, exc_info=exc)

        task.add_done_callback(finished)
        return task

    async def _wake(self, p: Parked, outcome: str, final: str, notify_success: bool) -> dict[str, Any]:
        now = self.clock.now()
        input_wake = p.strict_expiry and p.needs_input
        if input_wake and self._deadline_reached(p, now):
            await self._expire(p, now)
            return {"ok": False, "error": "park expired before the input wake"}
        prompt = build_prompt(p, outcome)
        ctx = WakeContext(parked=p, outcome=outcome, prompt=prompt)
        if not self.store.transition(p.id, models.WAKING, models.WAKING,
                                     expected_attempt=p.wake_attempt, wake_started_at=now,
                                     before_expiry=now if input_wake else None):
            return {"ok": False, "error": "wake no longer current"}
        try:
            report = await self._waker_for(p).fire(ctx)
        except asyncio.CancelledError:
            self._wake_uncertain(p)
            raise
        except Exception as e:
            return self._wake_failed(p, e)
        if isinstance(report, PendingWake):
            t = asyncio.create_task(self._finish_command(p, final, report, notify_success))
            self._commands[t] = report
            t.add_done_callback(self._commands.pop)
            return {"ok": True, "deferred": True, "report": report.report}
        link = report.get("wake_link") if isinstance(report, dict) else None
        if isinstance(report, dict) and report.get("deferred"):
            # The wake is handed to someone else (a laptop relay); the park stays `waking` until it
            # reports back. The human is told now, not when the laptop gets round to it.
            if link:
                self.store.set_fields(p.id, wake_link=link)
            log.info("park %s wake deferred via %s: %s", p.id, p.waker, report)
            self._notify_bg(self.store.get(p.id) or p, final)
            return {"ok": True, "deferred": True, "report": report}
        return self._wake_succeeded(p, final, report, notify_success)

    async def _finish_command(self, p: Parked, final: str, pending: PendingWake, notify_success: bool) -> None:
        try:
            report = await pending.completion
        except asyncio.CancelledError:
            self._wake_uncertain(p)
            raise
        except Exception as e:
            self._wake_failed(p, e)
        else:
            self._wake_succeeded(p, final, report, notify_success)

    def _wake_uncertain(self, p: Parked) -> bool:
        return self.store.transition(p.id, models.WAKING, models.WAKE_UNCERTAIN,
                                     expected_attempt=p.wake_attempt, finalized_at=self.clock.now(),
                                     last_error="wake dispatch was interrupted and may already have reached its "
                                                "destination; resume directly instead of retrying the wake")

    def _wake_failed(self, p: Parked, e: BaseException) -> dict[str, Any]:
        msg = f"waker {p.waker!r} failed: {type(e).__name__}: {e}"
        log.error("park %s: %s", p.id, msg)
        if self.store.transition(p.id, models.WAKING, models.WAKE_FAILED,
                                 expected_attempt=p.wake_attempt, last_error=msg):
            self._notify_bg(self.store.get(p.id) or p, models.WAKE_FAILED)
        return {"ok": False, "error": msg}

    def _wake_succeeded(self, p: Parked, final: str, report: dict[str, Any],
                        notify_success: bool) -> dict[str, Any]:
        fields: dict[str, Any] = self._wake_timestamps(final)
        link = report.get("wake_link")
        if link:
            fields["wake_link"] = link
        changed = self.store.transition(p.id, models.WAKING, final, expected_attempt=p.wake_attempt,
                                        before_expiry=fields["woken_at"] if p.strict_expiry and p.needs_input else None,
                                        **fields)
        log.info("park %s woken via %s: %s", p.id, p.waker, report)
        if changed and notify_success:
            self._notify_bg(self.store.get(p.id) or p, final)
        return {"ok": True, "report": report}

    def _wake_timestamps(self, final: str) -> dict[str, float]:
        now = self.clock.now()
        fields = {"woken_at": now}
        if final in {models.DONE, models.FAILED, models.EXPIRED, models.CANCELLED}:
            fields["finalized_at"] = now
        return fields

    def _backoff(self, p: Parked, error: str) -> None:
        attempts = p.attempts + 1
        delay = min(p.poll_interval_s * (2 ** min(attempts, 8)), MAX_BACKOFF)
        if self.store.transition(p.id, models.WAITING, models.WAITING, attempts=attempts,
                                 last_error=error[:1000], next_poll_at=self.clock.now() + delay):
            log.warning("park %s: %s (retry in %.0fs)", p.id, error, delay)

    def _block(self, p: Parked, error: str) -> bool:
        changed = self.store.transition(p.id, models.WAITING, models.BLOCKED_AUTH, last_error=error[:1000])
        if changed:
            log.error("park %s blocked on upstream auth/spawn: %s", p.id, error)
        return changed

    def _schedule(self, p: Parked, at_least: float | None = None, **fields: Any) -> None:
        """Next poll after the park's interval, or the server's suggested interval if that's longer
        (Tasks: clients poll "respecting the pollIntervalMs value")."""
        interval = max(p.poll_interval_s, at_least or 0.0)
        self.store.transition(p.id, models.WAITING, models.WAITING, next_poll_at=self.clock.now() + interval,
                              attempts=0, last_error=None, **fields)

    def _apply_task_ttl(self, p: Parked, poll: Any) -> None:
        """Servers may discard a task once its ttlMs has passed, so a park must not outwait it.
        Caps the park's expiry at createdAt + ttlMs and remembers why (for the expiry message)."""
        if not poll.ttl_s:
            return
        deadline = (poll.created_at or p.created_at) + poll.ttl_s
        if not math.isfinite(deadline) or (p.expires_at is not None and p.expires_at <= deadline):
            return
        args = dict(p.check_args or {})
        args.update(task_ttl_s=poll.ttl_s, task_expires_at=deadline)
        if self.store.shorten_task_expiry(p.id, deadline, args):
            p.expires_at, p.check_args = deadline, args
            log.info("park %s: upstream task lifetime ends at %.0f; park expiry capped to match", p.id, deadline)

    async def _check(self, p: Parked, now: float) -> bool:
        if p.wait_kind == models.WAIT_TIMER:
            if p.wake_at is not None and now >= p.wake_at:
                return await self.complete(p, models.DONE, {"kind": "timer", "wake_at": p.wake_at, "fired_at": now})
            self.store.set_fields(p.id, next_poll_at=min(p.wake_at or now, now + p.poll_interval_s))
            return False

        if p.wait_kind == models.WAIT_WEBHOOK:
            # Completed by Daemon.deliver_webhook; nothing to poll.
            self.store.set_fields(p.id, next_poll_at=now + 3600)
            return False

        if p.wait_kind == models.WAIT_EVENT:
            return await self._check_event(p)

        if p.wait_kind == models.WAIT_TICKET:
            assert p.upstream_server and p.check_tool
            async with self.upstream_wait(p):
                res = await self.upstream.call_tool(self.upstream_for(p), p.check_tool, p.check_args,
                                                    timeout=UPSTREAM_TIMEOUT_S)
            status, result = classify_ticket(res)
            if status == "pending":
                self._schedule(p)
                return False
            if status == "failed":
                return await self.complete(p, models.FAILED, result)
            return await self.complete(p, models.DONE, result)

        if p.wait_kind == models.WAIT_TASK:
            assert p.upstream_server and p.upstream_task_id
            route = self.upstream_for(p)
            handle = self.handles.get(p.id)
            try:
                async with self.upstream_wait(p):
                    if handle is not None and not isinstance(handle, tasks_adapter.TaskRef):
                        poll = await tasks_adapter.poll(handle)
                    else:
                        async with self.upstream.operation(route) as client:
                            if handle is None or handle.client is not client:
                                handle = await tasks_adapter.reattach(client, p.upstream_task_id)
                                if self.store.get(p.id) is not None:
                                    self.handles[p.id] = handle
                            poll = await tasks_adapter.poll(handle)
            except tasks_adapter.ReattachUnsupported as e:
                return await self.complete(
                    p, models.FAILED,
                    {"kind": "reattach_unsupported", "error": str(e), "upstream_task_id": p.upstream_task_id},
                )
            except Exception:
                if self.handles.get(p.id) is handle:
                    self.handles.pop(p.id, None)
                raise
            self._apply_task_ttl(p, poll)
            if p.strict_expiry and self._deadline_reached(p, checked_at := self.clock.now()):
                return await self._expire(p, checked_at)
            if poll.status == tasks_adapter.WORKING:
                self._schedule(p, at_least=poll.poll_interval_s)
                return False
            if poll.status == tasks_adapter.INPUT_REQUIRED:
                # The daemon has no model to answer; wake the agent with the question. The park
                # lands in input_required (not terminal); the agent calls answer(parked_id, responses).
                self._schedule(p, at_least=poll.poll_interval_s)
                return await self.complete(
                    p, models.INPUT_REQUIRED,
                    {"kind": "input_required", "input_requests": poll.input_requests, "message": poll.message,
                     "next": f"call answer(\"{p.id}\", {{<request_key>: <content>}}) then stop"},
                    final=models.INPUT_REQUIRED,
                )
            if poll.status == tasks_adapter.COMPLETED:
                return await self.complete(p, models.DONE, poll.result)
            return await self.complete(p, models.FAILED, {"kind": poll.status, "message": poll.message})

        raise UpstreamError(f"unknown wait_kind {p.wait_kind!r}")


def classify_ticket(res: Any) -> tuple[str, Any]:
    """Map a check-tool response onto (pending|done|failed, result).

    Accepts the convention {"status": ..., "result": ...}, a bare status string,
    or anything else (treated as a finished result)."""
    if isinstance(res, dict):
        st = str(res.get("status", "")).lower()
        payload = res.get("result", res)
        if st in PENDING_WORDS:
            return "pending", None
        if st in FAILED_WORDS:
            return "failed", res
        if st in DONE_WORDS or "result" in res:
            return "done", payload
        return "done", res
    if isinstance(res, str):
        s = res.strip().lower()
        if s in PENDING_WORDS:
            return "pending", None
        if s in FAILED_WORDS:
            return "failed", res
        return "done", res
    return "done", res


__all__ = ["Watcher", "classify_ticket", "NotTaskCapable"]
