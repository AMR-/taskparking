"""The watcher: one tick checks every due park and completes the ones that are ready.

Completion protocol (the double-wake rule):
    waiting --CAS--> waking  : exactly one tick wins
    fire waker
    waking  --CAS--> <final> : done | expired | failed
    on waker exception:
    waking  --CAS--> wake_failed (result kept; resume() works; retry_wake() re-fires)
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from typing import Any

from taskparking import events_adapter, models, tasks_adapter
from taskparking.clock import Clock
from taskparking.models import Parked
from taskparking.store import Store
from taskparking.upstream import NotTaskCapable, UpstreamAuthError, UpstreamError, UpstreamManager, UpstreamToolError
from taskparking.wakers import Registry, WakeContext, build_prompt
from taskparking.wakers.base import PendingWake

log = logging.getLogger("taskparking.watcher")

MAX_BACKOFF = 300.0
EVENT_TTL_MS = 3_600_000      # suggested lease for an event park's webhook subscription
EVENT_RENEW_MARGIN_S = 300.0  # renew up to this long before the grant ends
# Ticket convention: {"status": "pending"|"done"|"failed", "result": ...}
PENDING_WORDS = {"pending", "working", "running", "in_progress", "queued", "waiting"}
DONE_WORDS = {"done", "completed", "complete", "ok", "success", "succeeded", "finished"}
FAILED_WORDS = {"failed", "error", "cancelled", "canceled", "expired", "no_answer"}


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
        self._commands: dict[asyncio.Task[None], PendingWake] = {}
        self._last_relay_sweep = 0.0

    # -- public -------------------------------------------------------------

    def recover_stuck(self) -> int:
        """Daemon start: parks left in `waking` by a crash become wake_failed (result kept; retry-wake works)."""
        n = 0
        for p in self.store.stuck_waking():
            if self.store.open_relay_job(p.id) is not None:
                continue  # a laptop relay still owns this wake; it reports back (or times out)
            if self.store.transition(p.id, models.WAKING, models.WAKE_FAILED,
                                     expected_attempt=p.wake_attempt,
                                     last_error="daemon stopped while this park was being woken"):
                n += 1
        if n:
            log.warning("recovered %d park(s) stuck in waking -> wake_failed", n)
        return n

    async def tick(self) -> int:
        """Process every due park once. Returns number of parks completed this tick."""
        now = self.clock.now()
        completed = 0
        for p in self.store.due(now):
            try:
                if p.expires_at is not None and now >= p.expires_at:
                    expired: dict[str, Any] = {"kind": "expired", "at": now}
                    task_deadline = (p.check_args or {}).get("task_expires_at") if p.wait_kind == models.WAIT_TASK else None
                    if task_deadline is not None and now >= task_deadline:
                        expired["reason"] = ("the upstream task's lifetime (ttlMs) ran out; the server may have "
                                             "discarded it. Start the work again if it's still needed.")
                    if await self.complete(p, outcome=models.EXPIRED, result=expired,
                                           from_status=list(models.ACTIVE)):
                        completed += 1
                        if p.wait_kind == models.WAIT_EVENT:
                            self.end_event_subscription_bg(p)
                    continue
                if p.status != models.WAITING:
                    continue
                done = await self._check(p, now)
                if done:
                    completed += 1
            except UpstreamAuthError as e:
                if self._block(p, str(e)):
                    self._notify_bg(self.store.get(p.id) or p, models.BLOCKED_AUTH)
            except UpstreamToolError as e:
                # The upstream answered with a tool error (bad ticket id, etc.): permanent, not transient.
                await self.complete(p, models.FAILED, {"kind": "upstream_tool_error", "error": str(e)})
                completed += 1
            except UpstreamError as e:
                self._backoff(p, now, str(e))
            except Exception as e:  # noqa: BLE001 — a bad park must not stop the loop
                log.exception("park %s: unexpected error", p.id)
                self._backoff(p, now, f"{type(e).__name__}: {e}")
        await self.upstream.reap_idle(time.time())
        self.sweep_relay_jobs(now)
        return completed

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
        """Wait for background notifications (tests; daemon shutdown)."""
        if self._bg:
            await asyncio.wait(list(self._bg), timeout=timeout)

    async def stop_commands(self) -> None:
        """Stop locally supervised wakes before closing the store."""
        tasks = dict(self._commands)
        for pending in tasks.values():
            pending.completion.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # -- relay wakes (hosted) -------------------------------------------------------

    async def finish_relay_wake(self, parked_id: str, ok: bool, report: Any,
                                wake_attempt: str | None = None) -> bool:
        """A laptop relay reported on a deferred wake. The human was told when it was queued."""
        p = self.store.get(parked_id)
        if p is None or p.status != models.WAKING or p.wake_attempt != wake_attempt:
            return False
        if ok:
            final = p.outcome or models.DONE
            return self.store.transition(p.id, models.WAKING, final, expected_attempt=wake_attempt,
                                         **self._wake_timestamps(final))
        err = report.get("error") if isinstance(report, dict) else report
        changed = self.store.transition(p.id, models.WAKING, models.WAKE_FAILED,
                                        expected_attempt=wake_attempt,
                                        last_error=f"relay could not resume the agent: {err}"[:1000])
        if changed:
            self._notify_bg(self.store.get(p.id) or p, models.WAKE_FAILED)
        return changed

    def sweep_relay_jobs(self, now: float, every_s: float = 60.0) -> int:
        """Relay jobs nobody completed in time: wakes go to wake_failed (result kept)."""
        if now - self._last_relay_sweep < every_s:
            return 0
        self._last_relay_sweep = now
        n = 0
        for job in self.store.overdue_relay_jobs(now - self.relay_timeout_s):
            reason = "relay did not finish the wake" if job.get("claimed_at") is not None else "no relay picked up the job"
            if not self.store.expire_relay_job(job["id"], now, f"{reason} in time"):
                continue
            n += 1
            if job["kind"] == "wake" and job.get("parked_id"):
                hours = self.relay_timeout_s / 3600
                if self.store.transition(job["parked_id"], models.WAKING, models.WAKE_FAILED,
                                         expected_attempt=job["payload"].get("wake_attempt"),
                                         last_error=f"{reason} within {hours:g} h "
                                                    f"(is `taskparking relay` running on {job.get('machine')}?)"):
                    p = self.store.get(job["parked_id"])
                    if p is not None:
                        self._notify_bg(p, models.WAKE_FAILED)
        return n

    async def complete(self, p: Parked, outcome: str, result: Any = None, final: str | None = None,
                       from_status: str | list[str] = models.WAITING) -> bool:
        """Mark + wake. Returns False if another tick already took it. The intended final status is
        stored as `outcome` at claim time so a retry after a waker failure lands on the right status."""
        final = final or (outcome if outcome in models.TERMINAL else models.DONE)
        if not self.store.transition(p.id, from_status, models.WAKING, result=result, last_error=None, outcome=final,
                                     wake_attempt=secrets.token_hex(16)):
            return False
        fresh = self.store.get(p.id)
        assert fresh is not None
        await self._wake(fresh, outcome, final)
        if final != models.INPUT_REQUIRED:
            self.handles.pop(p.id, None)  # input_required: keep the handle; polling resumes after answer()
        return True

    async def answer(self, parked_id: str, responses: dict[str, Any]) -> dict[str, Any]:
        """Forward the resumed agent's answers to the upstream task and go back to waiting."""
        p = self.store.get(parked_id)
        if p is None:
            raise KeyError(parked_id)
        if not p.needs_input:
            raise RuntimeError(f"{parked_id} is {p.status}, not input_required")
        if p.wait_kind != models.WAIT_TASK or not (p.upstream_server and p.upstream_task_id):
            raise RuntimeError(f"{parked_id} is not an upstream task park")
        requests = p.result.get("input_requests") if isinstance(p.result, dict) else None
        if isinstance(requests, dict) and requests:
            unknown = responses.keys() - requests.keys()
            if unknown or not responses:
                raise ValueError(f"answer must use keys from result.input_requests: {sorted(requests)}")
        client = await self.upstream.client(p.upstream_server)
        await tasks_adapter.answer(client, p.upstream_task_id, responses)
        now = self.clock.now()
        if not self.store.transition(p.id, [models.WAKING, models.INPUT_REQUIRED, models.WAKE_FAILED], models.WAITING,
                                     expected_attempt=p.wake_attempt, result=None, last_error=None,
                                     next_poll_at=now + p.poll_interval_s, attempts=0):
            current = self.store.get(p.id)
            return {"parked_id": p.id, "status": current.status if current else None}
        return {"parked_id": p.id, "status": models.WAITING,
                "next": "Answer delivered. Stop; you will be woken again when the task finishes."}

    async def retry_wake(self, parked_id: str) -> dict[str, Any]:
        p = self.store.get(parked_id)
        if p is None:
            raise KeyError(parked_id)
        if not self.store.transition(p.id, models.WAKE_FAILED, models.WAKING,
                                     last_error=None, wake_attempt=secrets.token_hex(16)):
            raise RuntimeError(f"{parked_id} is {p.status}, not wake_failed")
        p = self.store.get(parked_id)
        assert p is not None
        final = p.outcome or (models.DONE if p.result is not None else models.FAILED)
        shown = final if final != models.INPUT_REQUIRED else models.INPUT_REQUIRED
        # A person asked for this retry; tell them only if it fails again.
        return await self._wake(p, shown, final, notify_success=False)

    async def cancel(self, parked_id: str) -> Parked:
        """Cancel an active wait, without trying to undo a wake already claimed."""
        p = self.store.get(parked_id)
        if p is None:
            raise KeyError(parked_id)
        # Claim cancellation before awaiting the upstream. Otherwise a watcher
        # can claim the wake while the cancellation request is in flight.
        changed = self.store.transition(p.id, list(models.ACTIVE), models.CANCELLED, finalized_at=self.clock.now())
        if changed:
            if p.wait_kind == models.WAIT_EVENT:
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
                if handle is None:  # e.g. after a daemon restart: cancel by task id
                    handle = await tasks_adapter.reattach(await self.upstream.client(p.upstream_server),
                                                          p.upstream_task_id)
                await tasks_adapter.cancel(handle)  # cooperative; the park is cancelled regardless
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
            client = await self.upstream.client(p.upstream_server)
            await events_adapter.unsubscribe_webhook(client, p.check_tool or "", args.get("arguments"),
                                                     args["webhook_url"])
        except Exception as e:  # noqa: BLE001
            log.info("park %s: unsubscribe failed (%s); it lapses at its TTL", p.id, type(e).__name__)

    async def _check_event(self, p: Parked, now: float) -> bool:
        assert p.upstream_server and p.check_tool
        args = dict(p.check_args or {})
        client = await self.upstream.client(p.upstream_server)
        if args.get("delivery") == "webhook":
            # Deliveries complete the park through the webhook receiver; here we only renew.
            sub = await events_adapter.subscribe_webhook(
                client, p.check_tool, args.get("arguments"), args["webhook_url"], p.webhook_secret or "",
                args.get("cursor"), EVENT_TTL_MS)
            args.update(refresh_before=sub.refresh_before, subscription_id=sub.id,
                        cursor=sub.cursor if sub.cursor is not None else args.get("cursor"))
            if sub.truncated:
                args["truncated"] = True
            self.store.set_fields(p.id, check_args=args, attempts=0, last_error=None,
                                  next_poll_at=self.event_renew_at(sub.refresh_before, now))
            fresh = self.store.get(p.id)
            if fresh is None or fresh.status in models.TERMINAL:
                self.end_event_subscription_bg(p)  # deleted/cancelled while awaiting renewal
            return False
        res = await events_adapter.poll(client, p.check_tool, args.get("arguments"), args.get("cursor"),
                                        max_events=1)
        if res.events:
            event = dict(res.events[0])
            if args.get("truncated") or res.truncated:
                event["note"] = "events may have been missed before this one (the server reported a gap)"
            return await self.complete(p, models.DONE, event)
        args["cursor"] = res.cursor
        if res.truncated:
            args["truncated"] = True
        self.store.set_fields(p.id, check_args=args)
        p.check_args = args
        self._schedule(p, now, at_least=res.next_poll_s)
        return False

    # -- internals ----------------------------------------------------------

    def _waker_for(self, p: Parked) -> Any:
        targets = None
        if self.tenants is not None:
            try:
                targets = self.tenants.get(p.tenant, p.user_id).targets
            except Exception as e:  # noqa: BLE001 — a broken tenant file must not stop built-in wakers
                log.error("park %s: tenant settings for %r unreadable: %s", p.id, p.tenant, e)
        return self.wakers.resolve(p.waker, targets)

    async def _wake(self, p: Parked, outcome: str, final: str, notify_success: bool = True) -> dict[str, Any]:
        prompt = build_prompt(p, outcome)
        ctx = WakeContext(parked=p, outcome=outcome, prompt=prompt)
        try:
            fired = self._waker_for(p).fire(ctx)
            # CommandWaker owns subprocess cancellation; don't detach it from its supervisor.
            report = await fired if p.waker == "command" else await asyncio.shield(fired)
        except asyncio.CancelledError as e:
            self._wake_failed(p, e)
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
            self._wake_failed(p, RuntimeError("daemon stopped before the resume command finished"))
            raise
        except Exception as e:
            self._wake_failed(p, e)
        else:
            self._wake_succeeded(p, final, report, notify_success)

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
        changed = self.store.transition(p.id, models.WAKING, final, expected_attempt=p.wake_attempt, **fields)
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

    def _backoff(self, p: Parked, now: float, error: str) -> None:
        attempts = p.attempts + 1
        delay = min(p.poll_interval_s * (2 ** min(attempts, 8)), MAX_BACKOFF)
        self.store.set_fields(p.id, attempts=attempts, last_error=error[:1000], next_poll_at=now + delay)
        log.warning("park %s: %s (retry in %.0fs)", p.id, error, delay)

    def _block(self, p: Parked, error: str) -> bool:
        changed = self.store.transition(p.id, models.WAITING, models.BLOCKED_AUTH, last_error=error[:1000])
        if changed:
            log.error("park %s blocked on upstream auth/spawn: %s", p.id, error)
        return changed

    def _schedule(self, p: Parked, now: float, at_least: float | None = None) -> None:
        """Next poll after the park's interval, or the server's suggested interval if that's longer
        (Tasks: clients poll "respecting the pollIntervalMs value")."""
        interval = max(p.poll_interval_s, at_least or 0.0)
        self.store.set_fields(p.id, next_poll_at=now + interval, attempts=0, last_error=None)

    def _apply_task_ttl(self, p: Parked, poll: Any) -> None:
        """Servers may discard a task once its ttlMs has passed, so a park must not outwait it.
        Caps the park's expiry at createdAt + ttlMs and remembers why (for the expiry message)."""
        if not poll.ttl_s:
            return
        deadline = (poll.created_at or p.created_at) + poll.ttl_s
        if p.expires_at is not None and p.expires_at <= deadline:
            return
        args = dict(p.check_args or {})
        args.update(task_ttl_s=poll.ttl_s, task_expires_at=deadline)
        self.store.set_fields(p.id, expires_at=deadline, check_args=args)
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
            return await self._check_event(p, now)

        if p.wait_kind == models.WAIT_TICKET:
            assert p.upstream_server and p.check_tool
            res = await self.upstream.call_tool(p.upstream_server, p.check_tool, p.check_args, timeout=30)
            status, result = classify_ticket(res)
            if status == "pending":
                self._schedule(p, now)
                return False
            if status == "failed":
                return await self.complete(p, models.FAILED, result)
            return await self.complete(p, models.DONE, result)

        if p.wait_kind == models.WAIT_TASK:
            assert p.upstream_server and p.upstream_task_id
            handle = self.handles.get(p.id)
            if handle is None:
                client = await self.upstream.client(p.upstream_server)
                try:
                    handle = await tasks_adapter.reattach(client, p.upstream_task_id)
                except tasks_adapter.ReattachUnsupported as e:
                    # Can't recover this one; surface it so the agent re-parks.
                    return await self.complete(
                        p, models.FAILED,
                        {"kind": "reattach_unsupported", "error": str(e), "upstream_task_id": p.upstream_task_id},
                    )
                self.handles[p.id] = handle
            poll = await tasks_adapter.poll(handle)
            self._apply_task_ttl(p, poll)
            if poll.status == tasks_adapter.WORKING:
                self._schedule(p, now, at_least=poll.poll_interval_s)
                return False
            if poll.status == tasks_adapter.INPUT_REQUIRED:
                # The daemon has no model to answer; wake the agent with the question. The park
                # lands in input_required (not terminal); the agent calls answer(parked_id, responses).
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
