"""The daemon: store + watcher + upstream manager + wakers behind an IPC socket.

`Daemon` is also usable in-process (the tests construct it directly and
call tick()). The CLI always talks to a running daemon over IPC.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import os
import re
import secrets
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from taskparking import __version__, events_adapter, models, stdwebhooks
from taskparking import watcher as watcher_mod
from taskparking.clock import Clock, clock_from_env
from taskparking.config import Config, UpstreamSpec, load_config
from taskparking.contacts import ContactsError
from taskparking.discovery import discover_all
from taskparking.handoff import HandoffError, validate
from taskparking.identity import LOCAL, Identity
from taskparking.ipc import DaemonUnavailable, IpcClient, IpcServer
from taskparking.models import Parked
from taskparking.notifier import Notifier
from taskparking.store import Store, make_store
from taskparking.tasks_adapter import task_id_of
from taskparking.tenants import Tenants
from taskparking.upstream import NotTaskCapable, UpstreamError, UpstreamManager, normalize_result
from taskparking.wakers import Registry, make_registry
from taskparking.wakers.relay import RelayWaker
from taskparking.wakers.targets import TargetWaker, platform_of
from taskparking.watcher import Watcher
from taskparking.webhook_receiver import WebhookReceiver

log = logging.getLogger("taskparking.daemon")


MIN_POLL_S = float(os.environ.get("TASKPARKING_MIN_POLL_S", "1.0"))  # tests lower it
_SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_MACHINE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_AGENTS = {"claude", "codex", "opencode", "unknown"}
LABEL_MAX = 80
NOTIFY_MAX = 20
LOCAL_AGENTS = {"claude", "codex", "opencode"}
EVENT_DELIVERY = {"auto", "poll", "webhook"}  # event parks; push isn't used (one open request per park)


def clean_label(label: str | None) -> str | None:
    """Labels show up in Slack, toasts and mail subjects: one line, no markup or mention syntax."""
    if label is None:
        return None
    s = " ".join(str(label).split())
    s = "".join(ch for ch in s if ch.isprintable() and ch not in "<>`*_~|@")
    s = s.strip()[:LABEL_MAX]
    return s or None


def clean_origin(origin: dict[str, Any] | None) -> dict[str, Any]:
    """Origin fields end up as argv of the command waker. One token is still an argument the
    CLI parses, so a session id like '--dangerously-skip-permissions' must never get through."""
    origin = dict(origin or {})
    sid = origin.get("session_id")
    if sid is not None:
        sid = str(sid)
        if not _SESSION_RE.match(sid):
            raise ValueError(f"invalid session_id {sid!r}: letters, digits, . _ : - only, not starting with '-'")
        origin["session_id"] = sid
    agent = origin.get("agent")
    if agent is not None:
        agent = str(agent).lower()
        if agent not in _AGENTS:
            raise ValueError(f"invalid origin agent {agent!r}; one of {sorted(_AGENTS)}")
        origin["agent"] = agent
    cwd = origin.get("cwd")
    if cwd is not None:
        cwd = str(cwd)
        if cwd.startswith("-") or "\x00" in cwd:
            raise ValueError("invalid cwd")
        origin["cwd"] = cwd
    machine = origin.get("machine")
    if machine is not None:
        machine = str(machine)
        if not _MACHINE_RE.match(machine):
            raise ValueError(f"invalid machine id {machine!r}: letters, digits, . _ - only")
        origin["machine"] = machine
    return origin


def _parse_when(wait_on: dict[str, Any], now: float) -> float:
    if "wake_at" in wait_on:
        return float(wait_on["wake_at"])
    if "in_seconds" in wait_on:
        return now + float(wait_on["in_seconds"])
    if "at" in wait_on:
        s = str(wait_on["at"]).replace("Z", "+00:00")
        t = dt.datetime.fromisoformat(s)
        if t.tzinfo is None:
            t = t.astimezone()  # naive -> local
        return t.timestamp()
    raise ValueError("timer wait_on needs one of: wake_at (epoch), in_seconds, at (ISO-8601)")


class Daemon:
    def __init__(
        self,
        cfg: Config | None = None,
        store: Store | None = None,
        clock: Clock | None = None,
        wakers: Registry | None = None,
        in_memory_upstreams: dict[str, Any] | None = None,
    ):
        self.cfg = cfg or load_config()
        self.clock = clock or clock_from_env()
        self.store = store or make_store(self.cfg)
        self._started_monotonic = time.monotonic()
        self._cwds: set[str] = set()
        self._spec_cache: dict[str, UpstreamSpec] = {}
        self.upstream = UpstreamManager(
            resolve=self.resolve_upstream,
            idle_seconds=self.cfg.daemon.idle_upstream_seconds,
            active_parks=self.store.active_for_upstream,
            in_memory=dict(in_memory_upstreams or {}),
        )
        self.wakers = wakers or make_registry(self.cfg)
        if not self.wakers.has("relay"):
            self.wakers.register(RelayWaker(self.store, self.clock))
        self.tenants = Tenants(self.cfg, self.store)
        self.notifier = Notifier(self.cfg, self.store, self.tenants, call_tool=self._route_call_tool,
                                 now=self.clock.now)
        self.watcher = Watcher(self.store, self.clock, self.upstream, self.wakers, notifier=self.notifier,
                               tenants=self.tenants,
                               relay_timeout_s=self.cfg.hosted.relay_job_timeout_hours * 3600)
        self._stop = asyncio.Event()
        self._next_retention_sweep: float | None = None
        self._ipc: IpcServer | None = None
        self.webhooks: WebhookReceiver | None = None
        if self.cfg.webhook_receiver.enabled:
            self.webhooks = WebhookReceiver(self.cfg.webhook_receiver, self.deliver_webhook, self._webhook_status,
                                            self._webhook_secret)
        self.hosted: Any = None  # taskparking.hosted.HostedServer when [hosted] is enabled

    # -- upstream resolution ------------------------------------------------

    def resolve_upstream(self, name: str) -> UpstreamSpec | None:
        if name not in self._spec_cache:
            # A miss may be a server added since discovery last ran.
            self._refresh_upstreams()
        return self._spec_cache.get(name)

    def _refresh_upstreams(self) -> None:
        merged: dict[str, UpstreamSpec] = {}
        if self._cwds:
            for cwd in sorted(self._cwds):
                merged.update(discover_all(self.cfg, cwd))
        else:
            merged = discover_all(self.cfg, None)
        self._spec_cache = merged

    def _note_cwd(self, cwd: str | None) -> None:
        if cwd and cwd not in self._cwds:
            self._cwds.add(cwd)
            self._spec_cache = {}

    async def _route_call_tool(self, server: str, tool: str, args: dict[str, Any]) -> Any:
        """Notification routes that go through an MCP tool (e.g. a mail server's send tool)."""
        return await self.upstream.call_tool(server, tool, args, timeout=30)

    def _check_upstream_allowed(self, server: str, identity: Identity) -> None:
        """Signed-in (hosted) callers may only make the daemon call upstreams an admin allowed:
        the daemon calls them with its own credentials."""
        if identity.is_local:
            return
        if server not in set(self.cfg.hosted.ticket_upstreams):
            raise ValueError(f"upstream {server!r} is not available to signed-in callers "
                             "([hosted].ticket_upstreams); use a webhook park and give the service webhook_url")

    # -- API (every method here is reachable over IPC) ----------------------

    async def ping(self) -> dict[str, Any]:
        return {
            "pid": os.getpid(),
            "version": __version__,
            "uptime_s": time.monotonic() - self._started_monotonic,
            "waiting": self.store.count_by_status(models.WAITING),
            "wakers": self.wakers.names(),
            "webhook_receiver": (self.webhooks.base_url if self.webhooks is not None and self.webhooks.port else
                                 "disabled" if self.webhooks is None else "not started"),
            "hosted": (self.hosted.base_url if self.hosted is not None else "disabled"),
            "store": self.store.backend,
        }

    async def discover(self, cwd: str | None = None) -> list[dict[str, Any]]:
        self._note_cwd(cwd)
        self._refresh_upstreams()
        out = [s.redacted() for s in self._spec_cache.values()]
        out += [{"name": n, "kind": "in_memory"} for n in self.upstream.in_memory]
        return sorted(out, key=lambda d: d["name"])

    async def park(
        self,
        handoff: str,
        wait_on: dict[str, Any],
        origin: dict[str, Any] | None = None,
        waker: str | None = None,
        expires_in_hours: float | None = None,
        label: str | None = None,
        notify: list[str] | None = None,
        identity: Identity | None = None,
    ) -> dict[str, Any]:
        warnings = validate(handoff)
        ident = identity or LOCAL
        origin = clean_origin(origin)
        self._note_cwd(origin.get("cwd") if ident.is_local else None)
        now = self.clock.now()
        kind = str(wait_on.get("kind", "")).lower()
        if kind not in models.WAIT_KINDS:
            raise ValueError(f"wait_on.kind must be one of {sorted(models.WAIT_KINDS)}")
        machine = origin.get("machine") if not ident.is_local else None
        waker, targets, notify = self._park_waker_and_notify(ident, waker, notify, machine)
        if waker in targets and not self.wakers.has(waker):
            platform = platform_of(targets[waker])
        elif ident.is_local or machine or origin.get("agent") in LOCAL_AGENTS:
            platform = "local"
        else:
            platform = "unknown"
        hours = expires_in_hours if expires_in_hours else self.cfg.daemon.default_expiry_hours  # 0/None -> default
        p = Parked(
            id=models.new_id(),
            created_at=now,
            handoff=handoff,
            wait_kind=kind,
            origin_agent=origin.get("agent"),
            origin_session_id=origin.get("session_id"),
            cwd=origin.get("cwd"),
            waker=waker,
            expires_at=now + hours * 3600 if hours else None,
            poll_interval_s=max(MIN_POLL_S, float(wait_on.get("poll_interval_s", 5.0))),
            tenant=ident.tenant,
            user_id=ident.user,
            user_email=ident.email,
            label=clean_label(label),
            notify=notify,
            platform=platform,
            origin_machine=machine,
        )
        if kind == models.WAIT_TIMER:
            p.wake_at = _parse_when(wait_on, now)
            p.next_poll_at = p.wake_at
            if p.expires_at is not None and p.expires_at <= p.wake_at:
                p.expires_at = p.wake_at + 3600
        elif kind == models.WAIT_TICKET:
            for k in ("server", "tool"):
                if not wait_on.get(k):
                    raise ValueError(f"ticket wait_on needs '{k}'")
            self._check_upstream_allowed(wait_on["server"], ident)
            if self.upstream.describe(wait_on["server"]) is None:
                raise ValueError(
                    f"unknown upstream {wait_on['server']!r}. Known: "
                    + ", ".join(d["name"] for d in await self.discover(origin.get("cwd")))
                )
            p.upstream_server = wait_on["server"]
            p.check_tool = wait_on["tool"]
            p.check_args = dict(wait_on.get("args") or {})
            p.next_poll_at = now + p.poll_interval_s
        elif kind == models.WAIT_WEBHOOK:
            p.webhook_token = secrets.token_urlsafe(24)
            p.webhook_secret = stdwebhooks.new_secret()
            p.next_poll_at = now + 3600
        elif kind == models.WAIT_TASK:
            for k in ("server", "task_id"):
                if not wait_on.get(k):
                    raise ValueError(f"task wait_on needs '{k}'")
            self._check_upstream_allowed(wait_on["server"], ident)
            p.upstream_server = wait_on["server"]
            p.upstream_task_id = wait_on["task_id"]
            p.next_poll_at = now + p.poll_interval_s
        elif kind == models.WAIT_EVENT:
            for k in ("server", "name"):
                if not wait_on.get(k):
                    raise ValueError(f"event wait_on needs '{k}'")
            arguments = wait_on.get("arguments") or {}
            delivery = str(wait_on.get("delivery") or "auto").lower()
            if not isinstance(arguments, dict):
                raise ValueError("event wait_on 'arguments' must be an object")
            if delivery not in EVENT_DELIVERY:
                raise ValueError(f"event wait_on 'delivery' must be one of {sorted(EVENT_DELIVERY)}")
            self._check_upstream_allowed(wait_on["server"], ident)
            if self.upstream.describe(wait_on["server"]) is None:
                raise ValueError(f"unknown upstream {wait_on['server']!r}")
            p.upstream_server = wait_on["server"]
            p.check_tool = str(wait_on["name"])
            p.check_args = {"arguments": arguments, "delivery": delivery}
            p.next_poll_at = now + p.poll_interval_s
        if ident.is_local:
            self.store.insert(p)
        else:
            self.store.insert_hosted(p, self.cfg.hosted.max_open_parks_per_user, ident.token_id)
        if kind == models.WAIT_EVENT:
            try:
                await self._start_event_park(p)
            except Exception:
                self.store.delete(p.id)  # never started: no half-made park left behind
                raise
            p = self.store.get(p.id) or p
        log.info("parked %s kind=%s waker=%s origin=%s owner=%s/%s", p.id, kind, waker, origin.get("agent"),
                 p.tenant, p.user_id)
        out = {"parked_id": p.id, "status": p.status, "wait_kind": kind, "warnings": warnings,
               "next": f"Stop here. You will be woken via {waker!r} when it completes; then call resume(\"{p.id}\")."}
        if p.label:
            out["label"] = p.label
        if kind == models.WAIT_EVENT:
            out["event"] = {"server": p.upstream_server, "name": p.check_tool,
                            "delivery": p.check_args.get("delivery")}
        if p.webhook_token and kind == models.WAIT_WEBHOOK:
            out["webhook_token"] = p.webhook_token
            url = self.public_webhook_url(p.webhook_token)
            if url is not None:
                out["webhook_url"] = url
                out["webhook_secret"] = p.webhook_secret
                out["callback"] = {"callback_url": url, "callback_secret": p.webhook_secret}
                out["next"] += (" Give webhook_url to the system that will finish this; it completes the park with "
                                "POST <json result> (add ?outcome=failed for a failure). A ticket server that "
                                "takes callback_url and callback_secret (convention level 3) gets both from "
                                "`callback`: it then sends a signed MCP Events delivery.")
            else:
                out["next"] += (" The HTTP webhook receiver is disabled; complete it locally with "
                                "`taskparking webhook-deliver <token> <json>`, or enable [webhook_receiver] in config.")
        return out

    async def call(
        self,
        server: str,
        tool: str,
        args: dict[str, Any] | None = None,
        handoff: str | None = None,
        origin: dict[str, Any] | None = None,
        waker: str | None = None,
        inline_wait_s: float = 20.0,
        label: str | None = None,
        notify: list[str] | None = None,
        identity: Identity | None = None,
    ) -> dict[str, Any]:
        """Call an upstream tool with the Tasks extension declared. Returns the
        result if it finishes within inline_wait_s, otherwise parks it."""
        ident = identity or LOCAL
        self._check_upstream_allowed(server, ident)
        origin = clean_origin(origin)
        self._note_cwd(origin.get("cwd") if ident.is_local else None)
        inline_wait_s = max(0.0, min(float(inline_wait_s), float(self.cfg.daemon.max_wait_seconds)))
        try:
            handle = await self.upstream.call_tool_task(server, tool, args)
        except NotTaskCapable:
            result = await self.upstream.call_tool(server, tool, args, timeout=max(inline_wait_s, 1))
            return {"result": result, "parked": False, "note": "upstream answered inline (not task-capable)"}
        try:
            st = await asyncio.wait_for(handle.wait(timeout=inline_wait_s), timeout=inline_wait_s + 5)
            status = str(getattr(st, "status", st))
        except Exception:  # noqa: BLE001
            # The task was already started. A failed inline wait does not mean
            # the task failed; park its ID so the watcher can check or reattach.
            status = "working"
        if status == "completed":
            res = await handle.result()
            return {"result": normalize_result(res), "parked": False}
        if status in ("failed", "cancelled"):
            return {"result": None, "parked": False, "error": f"upstream task {status}"}
        if not handoff:
            raise HandoffError(
                f"{server}.{tool} returned a task that is still running after {inline_wait_s:.0f}s. "
                "Call again with a `handoff` note so it can be parked."
            )
        out = await self.park(
            handoff=handoff,
            wait_on={"kind": models.WAIT_TASK, "server": server, "task_id": task_id_of(handle)},
            origin=origin,
            waker=waker,
            label=label,
            notify=notify,
            identity=identity,
        )
        self.watcher.handles[out["parked_id"]] = handle
        out["parked"] = True
        return out

    async def park_note(self, parked_id: str, handoff: str, identity: Identity | None = None) -> dict[str, Any]:
        warnings = validate(handoff)
        p = self._get(parked_id, identity)
        self.store.set_fields(p.id, handoff=handoff)
        return {"parked_id": p.id, "warnings": warnings}

    async def wait(self, parked_id: str, max_seconds: float = 30.0, identity: Identity | None = None) -> dict[str, Any]:
        max_seconds = min(float(max_seconds), float(self.cfg.daemon.max_wait_seconds))
        deadline = time.monotonic() + max_seconds
        while True:
            p = self._get(parked_id, identity)
            if p.needs_input:
                return {"still_waiting": False, **await self.resume(parked_id, identity)}
            if p.status not in models.POLLING:
                return {"still_waiting": False, **p.public()}
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {"still_waiting": True, "parked_id": p.id, "status": p.status,
                        "hint": "Still running. Either call wait again, or stop and let the waker resume you."}
            await asyncio.sleep(min(0.5, remaining))

    async def resume(self, parked_id: str, identity: Identity | None = None) -> dict[str, Any]:
        p = self._get(parked_id, identity)
        out = p.public()
        if p.needs_input:
            if p.status == models.WAKING:
                out["status"] = models.INPUT_REQUIRED
                out["wake_pending"] = True
            out["hint"] = ("the upstream task asked a question (see result.input_requests); "
                           f"call answer(\"{p.id}\", responses) then stop")
        elif p.status == models.BLOCKED_AUTH:
            out["hint"] = ("TaskParking could not start or authenticate to the upstream (see last_error). "
                           "Fix the credentials, then cancel_parked and park again.")
        elif p.status in models.ACTIVE:
            out["hint"] = "not finished yet; result is null"
        elif p.status == models.WAKING:
            out["hint"] = "the upstream outcome is available; the wake has not finished yet"
        elif p.status == models.WAKE_FAILED:
            out["hint"] = "finished, but the waker failed; the result is here, continue the work"
        return out

    async def list(self, status: str | None = None, server: str | None = None, limit: int = 50,
                   identity: Identity | None = None, tenant: str | None = None,
                   user: str | None = None) -> list[dict[str, Any]]:
        """identity: signed-in caller -> only their own parks. Without one (the local socket
        owner, i.e. the admin), optional tenant/user filters."""
        limit = max(1, min(int(limit), 1000))
        if identity is not None:
            tenant, user = identity.tenant, identity.user
        return [p.public() for p in self.store.list(status=status, upstream_server=server, limit=limit,
                                                    tenant=tenant, user_id=user)]

    async def cancel(self, parked_id: str, identity: Identity | None = None) -> dict[str, Any]:
        self._get(parked_id, identity)
        p = await self.watcher.cancel(parked_id)
        return p.public()

    async def retry_wake(self, parked_id: str, identity: Identity | None = None) -> dict[str, Any]:
        self._get(parked_id, identity)
        return await self.watcher.retry_wake(parked_id)

    async def answer(self, parked_id: str, responses: dict[str, Any], identity: Identity | None = None) -> dict[str, Any]:
        self._get(parked_id, identity)
        return await self.watcher.answer(parked_id, responses)

    async def notifications(self, parked_id: str, identity: Identity | None = None) -> list[dict[str, Any]]:
        """Every notification attempt for a park (who, how, whether it was delivered)."""
        p = self._get(parked_id, identity)
        return self.store.notifications(p.id)

    async def notify_test(self, contacts: list[str] | None = None, tenant: str | None = None) -> dict[str, Any]:
        """Send a test notification to contact ids (default: [notify].default). Admin only (local socket)."""
        return await self.notifier.send_test(tenant or models.LOCAL_TENANT, contacts)

    async def whoami(self, identity: Identity | None = None) -> dict[str, Any]:
        return (identity or LOCAL).public()

    # -- relay (hosted <-> a user's laptop) ------------------------------------------

    async def relay_poll(self, machine: str, wait_s: float = 25.0, identity: Identity | None = None) -> dict[str, Any]:
        """A laptop relay asks for work. Long-polls up to wait_s. Returns {"jobs": [...]}."""
        if identity is None or identity.is_local:
            raise ValueError("relay_poll needs a signed-in identity")
        machine = clean_origin({"machine": machine})["machine"]
        wait_s = max(0.0, min(float(wait_s), 55.0))
        deadline = time.monotonic() + wait_s
        lease = self.cfg.hosted.relay_lease_seconds
        while True:
            now = self.clock.now()
            self.store.touch_relay(identity.tenant, identity.user, machine, now, token_id=identity.token_id)
            jobs = self.store.claim_relay_jobs(identity.tenant, identity.user, machine, now, lease)
            if jobs or time.monotonic() >= deadline or self._stop.is_set():
                return {"jobs": jobs}
            await asyncio.sleep(1.0)

    async def relay_done(self, job_id: str, ok: bool, report: Any = None,
                         identity: Identity | None = None) -> dict[str, Any]:
        if identity is None or identity.is_local:
            raise ValueError("relay_done needs a signed-in identity")
        job = self.store.finish_relay_job(job_id, identity.tenant, identity.user, bool(ok), report, self.clock.now())
        if job is None:
            raise KeyError(f"no open relay job {job_id!r}")
        changed = False
        if job["kind"] == "wake" and job.get("parked_id"):
            changed = await self.watcher.finish_relay_wake(job["parked_id"], bool(ok), report,
                                                          job["payload"].get("wake_attempt"))
        return {"job": job_id, "closed": True, "park_updated": changed}

    def public_webhook_url(self, token: str) -> str | None:
        """Where outside systems POST to complete this park, or None if no receiver is reachable."""
        if self.cfg.hosted.enabled and (self.hosted is not None or self.cfg.hosted.public_url):
            return self.webhook_url_for(token)
        if self.webhooks is not None:
            return self.webhooks.url_for(token)
        return None

    def webhook_url_for(self, token: str) -> str:
        base = (self.hosted.base_url if self.hosted is not None else (self.cfg.hosted.public_url or "")).rstrip("/")
        return f"{base}/webhook/{token}"

    def _park_waker_and_notify(self, ident: Identity, waker: str | None, notify: list[str] | None,
                               machine: str | None) -> tuple[str, dict[str, dict[str, Any]], list[str] | None]:
        """Validate the waker and the contact ids against the caller's tenant settings."""
        try:
            settings = self.tenants.get(ident.tenant, ident.user)
        except (ContactsError, OSError, ValueError) as e:
            if notify:
                raise ValueError(f"cannot check notify ids: contacts/wakers settings are invalid: {e}") from e
            log.error("tenant %s settings unreadable (%s); parking with defaults", ident.tenant, e)
            settings = None
        targets = settings.targets if settings is not None else {}
        if notify is not None:
            if not isinstance(notify, list) or len(notify) > NOTIFY_MAX:
                raise ValueError(f"notify must be a list of at most {NOTIFY_MAX} contact ids")
            # settings is None only when notify == [] here (a non-empty list raised above)
            notify = settings.contacts.validate_ids(notify) if settings is not None else []
        waker = waker or self.cfg.wakers.default
        if not ident.is_local:
            if waker == "command":
                if not machine:
                    raise ValueError("the command waker runs on your own computer; on a hosted TaskParking use a "
                                     "named target (see parking_status) or notify")
                waker = "relay"
            elif waker == "relay" and not machine:
                raise ValueError("the relay waker is only for agents parking from a laptop")
        elif waker == "relay":
            raise ValueError("the relay waker is only for hosted parks from a laptop; use command")
        if not self.wakers.has(waker):
            self.wakers.resolve(waker, targets)  # raises KeyError listing what exists
            TargetWaker(waker, targets[waker])  # validates the target definition now, not at wake time
        return waker, targets, notify

    async def _start_event_park(self, p: Parked) -> None:
        """Subscribe an event park: by webhook when the server offers it and this TaskParking has a
        public https receiver, else by polling from "now". Raises ValueError with the reason."""
        assert p.upstream_server and p.check_tool
        name, args = p.check_tool, dict(p.check_args.get("arguments") or {})
        wanted = p.check_args.get("delivery", "auto")
        try:
            client = await self.upstream.client(p.upstream_server)
            modes = await events_adapter.delivery_modes(client, name)
        except events_adapter.EventsUnavailable as e:
            raise ValueError(f"{p.upstream_server} can't be waited on with events: {e}") from e
        except UpstreamError as e:
            raise ValueError(f"{p.upstream_server}: {e}") from e
        token = secrets.token_urlsafe(24)
        url = self.public_webhook_url(token)
        can_webhook = "webhook" in modes and url is not None and url.startswith("https://")
        if wanted == "webhook" and not can_webhook:
            why = ("the server doesn't offer webhook delivery for it" if "webhook" not in modes
                   else "this TaskParking has no public https webhook URL ([hosted].public_url or "
                        "[webhook_receiver].public_url)")
            raise ValueError(f"can't wait on {name!r} by webhook: {why}")
        if wanted in ("auto", "webhook") and can_webhook:
            assert url is not None
            secret = stdwebhooks.new_secret()
            # Stored before subscribing: the server's verification challenge arrives during the call.
            self.store.set_fields(p.id, webhook_token=token, webhook_secret=secret)
            try:
                sub = await events_adapter.subscribe_webhook(client, name, args, url, secret, None,
                                                             watcher_mod.EVENT_TTL_MS)
            except UpstreamError as e:
                if wanted == "webhook":
                    raise ValueError(str(e)) from e
                log.warning("park %s: webhook subscription failed (%s); polling instead", p.id, e)
                self.store.set_fields(p.id, webhook_token=None, webhook_secret=None)
            else:
                state = {**p.check_args, "delivery": "webhook", "cursor": sub.cursor, "subscription_id": sub.id,
                         "refresh_before": sub.refresh_before, "webhook_url": url}
                self.store.set_fields(p.id, check_args=state, next_poll_at=self.watcher.event_renew_at(
                    sub.refresh_before, self.clock.now()))
                if self.store.get(p.id) is None:
                    p.check_args = state
                    await self.watcher.end_event_subscription(p)
                    raise ValueError("account was deleted while subscribing")
                return
        if "poll" not in modes:
            raise ValueError(f"can't wait on {name!r}: the server offers {modes}, and TaskParking waits by poll "
                             "or (with a public https receiver) webhook")
        try:
            first = await events_adapter.poll(client, name, args, None)  # "from now": no events, a cursor
        except UpstreamError as e:
            raise ValueError(str(e)) from e
        state = {**p.check_args, "delivery": "poll", "cursor": first.cursor}
        self.store.set_fields(p.id, check_args=state,
                              next_poll_at=self.clock.now() + max(p.poll_interval_s, first.next_poll_s or 0.0))

    def _webhook_status(self, token: str) -> str | None:
        p = self.store.get_by_webhook_token(token)
        return p.status if p else None

    def _webhook_secret(self, token: str) -> str | None:
        p = self.store.get_by_webhook_token(token)
        return p.webhook_secret if p else None

    async def deliver_webhook(self, token: str, payload: Any = None, failed: bool = False) -> dict[str, Any]:
        p = self.store.get_by_webhook_token(token)
        if p is None:
            raise KeyError("no park with that webhook token")
        ok = await self.watcher.complete(p, models.FAILED if failed else models.DONE, payload)
        if ok and p.wait_kind == models.WAIT_EVENT:
            self.watcher.end_event_subscription_bg(p)  # one event was all we wanted
        return {"parked_id": p.id, "completed": ok}

    async def tick(self) -> int:
        changed = await self.watcher.tick()
        days = self.cfg.store.retention_days
        now = self.clock.now()
        if days and (self._next_retention_sweep is None or now >= self._next_retention_sweep):
            removed = self.store.prune_finished(now - days * 86_400)
            self._next_retention_sweep = now + 86_400
            if removed:
                log.info("store retention removed %d finished parks", removed)
        return changed

    async def shutdown(self) -> dict[str, Any]:
        self._stop.set()
        return {"stopping": True}

    def _get(self, parked_id: str, identity: Identity | None = None) -> Parked:
        """identity None = the local socket owner (sees everything). A signed-in caller only sees
        their own parks; anyone else's look exactly like a missing park."""
        p = self.store.get(parked_id)
        if p is None or (identity is not None and (p.tenant, p.user_id) != (identity.tenant, identity.user)):
            raise KeyError(f"no park {parked_id!r}")
        return p

    # -- IPC dispatch ----------------------------------------------------------

    IPC_METHODS = {"ping", "discover", "park", "call", "park_note", "wait", "resume", "list", "cancel",
                   "retry_wake", "answer", "deliver_webhook", "shutdown", "tick", "notifications", "notify_test",
                   "whoami"}

    async def handle(self, method: str, params: dict[str, Any]) -> Any:
        """Local socket. The caller is the machine owner: no identity, full access."""
        if method not in self.IPC_METHODS:
            raise ValueError(f"unknown method {method!r}")
        params = {k: v for k, v in params.items() if k != "identity"}
        return await getattr(self, method)(**params)

    # -- lifecycle ----------------------------------------------------------

    async def run(self) -> None:
        self.watcher.recover_stuck()
        try:
            self.tenants.get(models.LOCAL_TENANT)  # surface a broken contacts file now, not at the first wake
        except Exception as e:  # noqa: BLE001
            log.error("notification settings are invalid (%s); notifications will fail until fixed. "
                      "Run `taskparking contacts check`.", e)
        self._ipc = IpcServer(self.handle, self.cfg.socket_path, self.cfg.port_file)
        await self._ipc.start()
        if self.webhooks is not None:
            await self.webhooks.start()
        if self.cfg.hosted.enabled:
            from taskparking.hosted import HostedServer

            self.hosted = HostedServer(self, self.cfg)
            await self.hosted.start()
        log.info("daemon %s listening (pid %s)", __version__, os.getpid())
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self._stop.set)
            except (NotImplementedError, RuntimeError):
                pass
        try:
            while not self._stop.is_set():
                try:
                    await self.tick()
                except Exception:  # noqa: BLE001
                    log.exception("tick failed")
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=self.cfg.daemon.tick_seconds)
                except asyncio.TimeoutError:
                    pass
        finally:
            await self._ipc.stop()
            if self.webhooks is not None:
                await self.webhooks.stop()
            if self.hosted is not None:
                await self.hosted.stop()
            await self.watcher.stop_commands()
            await self.watcher.drain(timeout=10)
            await self.upstream.close_all()
            self.store.close()
            log.info("daemon stopped")


# -- process-level helpers ------------------------------------------------------

ALREADY_RUNNING = 3  # exit code: another daemon holds the lock


class _Lock:
    """Single-daemon lock. POSIX: flock on daemon.lock (released automatically when the
    process dies, so a reboot or SIGKILL never leaves a stale lock, and PID reuse is
    irrelevant). Windows: PID file with a real liveness query."""

    def __init__(self, path: Path):
        self.path = path
        self._fd: int | None = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if sys.platform != "win32":
            import fcntl

            fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                os.close(fd)
                return False
            os.ftruncate(fd, 0)
            os.write(fd, str(os.getpid()).encode())
            self._fd = fd  # keep open for the life of the process
            return True
        from taskparking.procs import pid_alive

        if self.path.exists():
            try:
                if pid_alive(int(self.path.read_text().strip())):
                    return False
            except ValueError:
                pass
            try:
                self.path.unlink()
            except OSError:
                return False
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return False
        with os.fdopen(fd, "w") as f:
            f.write(str(os.getpid()))
        return True

    def release(self) -> None:
        try:
            if sys.platform != "win32":
                if self._fd is not None:
                    os.close(self._fd)  # drops the flock
                    self._fd = None
            elif self.path.exists() and self.path.read_text().strip() == str(os.getpid()):
                self.path.unlink()
        except OSError:
            pass


def run_daemon(cfg: Config | None = None, foreground: bool = True) -> int:
    cfg = cfg or load_config()
    cfg.home.mkdir(parents=True, exist_ok=True)
    try:
        cfg.home.chmod(0o700)  # results and webhook tokens live here
    except OSError:
        pass
    logging.basicConfig(
        level=os.environ.get("TASKPARKING_LOG", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.StreamHandler(sys.stderr)] if foreground else [logging.FileHandler(cfg.log_path)],
    )
    lock = _Lock(cfg.lock_path)
    if not lock.acquire():
        print("taskparking daemon already running", file=sys.stderr)
        # Under a service manager, "already running" is success (no restart loop); from a shell it's exit 3.
        return 0 if os.environ.get("TASKPARKING_SERVICE") == "1" else ALREADY_RUNNING
    try:
        asyncio.run(Daemon(cfg).run())
    finally:
        lock.release()
    return 0


def spawn_detached(cfg: Config) -> None:
    cfg.home.mkdir(parents=True, exist_ok=True)
    with cfg.log_path.open("ab") as log_f:
        kwargs: dict[str, Any] = {"stdin": subprocess.DEVNULL, "stdout": log_f, "stderr": log_f, "close_fds": True}
        if sys.platform == "win32":
            kwargs["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        subprocess.Popen([sys.executable, "-m", "taskparking", "daemon"], **kwargs)


async def connect(cfg: Config, auto_start: bool | None = None, timeout: float = 8.0) -> IpcClient:
    """Connect to the daemon, starting it if allowed and needed."""
    client = IpcClient(cfg.socket_path, cfg.port_file)
    try:
        await client.connect()
        return client
    except DaemonUnavailable:
        pass
    if not (cfg.daemon.auto_start if auto_start is None else auto_start):
        raise DaemonUnavailable("taskparking daemon is not running (run `taskparking daemon` or `taskparking install-service`)")
    spawn_detached(cfg)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        await asyncio.sleep(0.25)
        try:
            await client.connect()
            return client
        except DaemonUnavailable:
            continue
    raise DaemonUnavailable(f"daemon did not come up within {timeout}s; see {cfg.log_path}")
