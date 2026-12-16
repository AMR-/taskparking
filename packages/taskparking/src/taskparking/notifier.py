"""Tell people about parks: after every wake attempt, and when a park needs a human.

Messages are pointers, never results: which park, what happened, and how to
continue ("tell your agent: resume P-..."). The result and the handoff note
stay behind TaskParking's sign-in.

Delivery per contact method:
  log       daemon log only
  desktop   a desktop toast (locally), or a toast on the user's laptop through
            their relay (hosted)
  slack     POST to a Slack incoming-webhook URL (the contact's address)
  webhook   signed POST to the contact's address (route it to Power Automate,
            Zapier, n8n, ... for anything else)
  anything else (email, teams, sms, ...): through [notify.routes.<method>]:
            an MCP tool you already have (e.g. a mail server's send tool), or a
            webhook. TaskParking never sends email itself.

Every attempt is recorded (`taskparking notifications P-...`). Notification
failures never change a park's status and never raise.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import time
from typing import Any, Awaitable, Callable

from taskparking import models
from taskparking.config import Config, expand_env, require_secret
from taskparking.contacts import BUILTIN_IDS, Contact
from taskparking.models import Parked
from taskparking.store import Store
from taskparking.tenants import TenantSettings, Tenants
from taskparking.wakers.httppost import post_json

log = logging.getLogger("taskparking.notify")

# call_tool(server, tool, args) -> result; raises on failure. The daemon passes its upstream manager.
CallTool = Callable[[str, str, dict[str, Any]], Awaitable[Any]]

RELAY_SEEN_WITHIN_S = 7 * 24 * 3600
_FIELD = re.compile(r"\{(address|name|title|body|park_id|event|label|link)\}")

PHRASES = {
    models.DONE: "is done",
    models.FAILED: "failed",
    models.EXPIRED: "expired before it finished",
    models.INPUT_REQUIRED: "needs an answer",
    models.WAKE_FAILED: "is ready, but the agent could not be started automatically",
    models.BLOCKED_AUTH: "is blocked: TaskParking can't reach or sign in to the service it waits on",
    models.CANCELLED: "was cancelled",
}


def sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def render_fields(template: Any, values: dict[str, str]) -> Any:
    """Fill {address} {name} {title} {body} {park_id} {event} {label} {link} in route args.
    Only these names; no attribute access or format specs (unlike str.format)."""
    if isinstance(template, str):
        return _FIELD.sub(lambda m: values.get(m.group(1), ""), template)
    if isinstance(template, list):
        return [render_fields(v, values) for v in template]
    if isinstance(template, dict):
        return {k: render_fields(v, values) for k, v in template.items()}
    return template


def message(p: Parked, event: str, local: bool) -> tuple[str, str]:
    who = f"{p.label} ({p.id})" if p.label else p.id
    title = f"TaskParking: {who} {PHRASES.get(event, event)}"
    lines = [f"Park {who} {PHRASES.get(event, event)}."]
    if event == models.INPUT_REQUIRED:
        lines.append(f"The task is asking a question. Tell your agent: resume {p.id}")
    elif event == models.BLOCKED_AUTH:
        lines.append(f"Fix the credentials for {p.upstream_server or 'the upstream server'}, then tell your agent: "
                     f"resume {p.id}")
    elif event == models.CANCELLED:
        pass
    else:
        lines.append(f"To continue, tell your agent: resume {p.id}")
    if local and event != models.CANCELLED:
        lines.append(f"Or run: taskparking resume {p.id}")
    if p.wake_link:
        lines.append(f"Conversation: {p.wake_link}")
    return title, "\n".join(lines)


class Notifier:
    def __init__(self, cfg: Config, store: Store, tenants: Tenants, call_tool: CallTool | None = None,
                 now: Callable[[], float] = time.time, desktop: Callable[[str, str], Awaitable[bool]] | None = None):
        self.cfg = cfg
        self.store = store
        self.tenants = tenants
        self.call_tool = call_tool
        self.now = now
        if desktop is None:
            from taskparking.wakers.notify import desktop_notify

            desktop = desktop_notify
        self.desktop = desktop

    # -- public ------------------------------------------------------------------

    async def notify(self, p: Parked, event: str) -> dict[str, Any]:
        """Never raises. Returns {"event", "deliveries": [...]} or {"skipped": reason}."""
        try:
            return await asyncio.wait_for(self._notify(p, event), timeout=120)
        except Exception as e:  # noqa: BLE001 — notifications must never break the watcher
            log.warning("notifications for %s (%s) failed: %s", p.id, event, e)
            return {"event": event, "error": f"{type(e).__name__}: {e}"}

    async def _notify(self, p: Parked, event: str) -> dict[str, Any]:
        settings = self.tenants.get(p.tenant, p.user_id)
        if event not in settings.notify_on:
            return {"event": event, "skipped": "event not in [notify].on"}
        ids = p.notify if p.notify is not None else settings.notify_default
        return await self._send(p, event, list(ids), settings, record=True)

    async def send_test(self, tenant: str, ids: list[str] | None = None) -> dict[str, Any]:
        """`taskparking notify-test`: send a sample message to contact ids (default: [notify].default).
        Uses a throwaway park id; nothing is stored."""
        settings = self.tenants.get(tenant)
        ids = settings.contacts.validate_ids(ids) if ids else list(settings.notify_default)
        p = Parked(id="P-00000000", created_at=self.now(), handoff="", wait_kind=models.WAIT_TIMER,
                   status=models.DONE, tenant=tenant, label="TaskParking test notification", notify=ids)
        return await self._send(p, models.DONE, ids, settings, record=False)

    async def _send(self, p: Parked, event: str, ids: list[str], settings: TenantSettings,
                    record: bool) -> dict[str, Any]:
        local = p.tenant == models.LOCAL_TENANT
        title, body = message(p, event, local)
        deliveries = []
        for cid in settings.contacts.expand(ids):
            for contact in self._resolve(cid, p, settings):
                ok, detail = await self._deliver(contact, p, event, title, body, settings)
                deliveries.append({"contact": cid, "method": contact.method, "ok": ok, "detail": detail})
                if not record:
                    continue
                try:
                    self.store.log_notification(p.id, self.now(), event, cid, contact.method, ok, detail,
                                                require_park=True)
                except Exception as e:  # noqa: BLE001
                    log.warning("could not record notification for %s: %s", p.id, e)
        if not any(d["ok"] for d in deliveries):
            log.warning("park %s (%s): no notification was delivered: %s", p.id, event, deliveries)
        return {"event": event, "deliveries": deliveries}

    # -- contacts ------------------------------------------------------------------

    def _resolve(self, cid: str, p: Parked, settings: TenantSettings) -> list[Contact]:
        c = settings.contacts.contacts.get(cid)
        if c is not None:
            return [c]
        if cid == "log":
            return [Contact("log", "log")]
        if cid == "me":
            if p.tenant == models.LOCAL_TENANT:
                return [Contact("me", "desktop")]
            out = [Contact("me", "log")]
            if p.user_email and "email" in settings.routes:
                out.append(Contact("me", "email", p.user_email))
            out.append(Contact("me", "desktop"))  # delivered only if the user runs a relay
            return out
        assert cid not in BUILTIN_IDS
        return [Contact(cid, "log")]  # unknown here (contacts file changed since the park); log it

    # -- delivery ------------------------------------------------------------------

    async def _deliver(self, c: Contact, p: Parked, event: str, title: str, body: str,
                       settings: TenantSettings) -> tuple[bool, str]:
        try:
            if c.method == "log":
                log.info("%s | %s", title, body.replace("\n", " | "))
                return True, "logged"
            if c.method == "desktop":
                return await self._desktop(p, title, body)
            if c.method == "slack":
                url = expand_env(c.address or "")
                if not url:
                    return False, "slack address expands to empty"
                await post_json(url, {"text": f"*{title}*\n{body}"}, retries=self.cfg.wakers.retries,
                                backoff_s=self.cfg.wakers.retry_backoff_s)
                return True, "posted"
            payload = self._payload(c, p, event, title, body)
            if c.method == "webhook":
                return await self._signed_post(expand_env(c.address or ""), payload, None)
            route = settings.routes.get(c.method)
            if route is None:
                return False, f"no [notify.routes.{c.method}] configured; TaskParking doesn't send {c.method} itself"
            return await self._route(route, c, payload)
        except Exception as e:  # noqa: BLE001
            return False, f"{type(e).__name__}: {e}"[:500]

    def _payload(self, c: Contact, p: Parked, event: str, title: str, body: str) -> dict[str, Any]:
        return {
            "event": f"taskparking.park.{event}",
            "park_id": p.id,
            "status": p.status,
            "label": p.label or "",
            "title": title,
            "body": body,
            "link": p.wake_link or "",
            "method": c.method,
            "address": expand_env(c.address or ""),
            "name": c.name or "",
            "sent_at": self.now(),
        }

    async def _desktop(self, p: Parked, title: str, body: str) -> tuple[bool, str]:
        if p.tenant == models.LOCAL_TENANT and not p.origin_machine:
            ok = await self.desktop(title, body)
            return ok, "shown" if ok else "no desktop notifier available here"
        # Hosted (or a laptop's park on a hosted instance): toast through the user's relay.
        now = self.now()
        machines = self.store.relays(p.tenant, p.user_id, now - RELAY_SEEN_WITHIN_S)
        if not machines:
            return False, "no relay connected for this user (run `taskparking relay` on the laptop)"
        target = p.origin_machine if p.origin_machine in machines else None
        job = self.store.enqueue_relay_job(p.tenant, p.user_id, target, p.id, "notify",
                                           {"title": title, "body": body}, now, require_park=True)
        return True, f"queued for relay ({target or 'any of ' + ', '.join(machines)}) as {job}"

    async def _signed_post(self, url: str, payload: dict[str, Any], secret_ref: str | None) -> tuple[bool, str]:
        if not url:
            return False, "webhook address expands to empty"
        body = json.dumps(payload, default=str).encode()
        headers: dict[str, str] = {}
        secret = require_secret(secret_ref or self.cfg.notify.webhook_secret, "[notify] webhook secret")
        if secret:
            headers["X-TaskParking-Signature"] = sign(secret, body)
        res = await post_json(url, None, headers, body=body, retries=self.cfg.wakers.retries,
                              backoff_s=self.cfg.wakers.retry_backoff_s)
        return True, f"HTTP {res.status}"

    async def _route(self, route: dict[str, Any], c: Contact, payload: dict[str, Any]) -> tuple[bool, str]:
        from taskparking.stored_targets import StoredDestination

        stored = route.get("_stored")
        if isinstance(stored, StoredDestination):
            spec = stored.spec()
            body = json.dumps(payload, default=str).encode()
            headers = {}
            if secret := spec.get("secret"):
                headers["X-TaskParking-Signature"] = sign(secret, body)
            res = await stored.post(spec["url"], None, headers, body=body)
            return True, f"HTTP {res.status}"
        if "mcp" in route:
            spec = route["mcp"] or {}
            server, tool = spec.get("server"), spec.get("tool")
            if not server or not tool:
                return False, f"[notify.routes.{c.method}].mcp needs server and tool"
            if self.call_tool is None:
                return False, "MCP routes are not available in this process"
            values = {k: str(payload.get(k, "")) for k in ("address", "name", "title", "body", "park_id", "event",
                                                         "label", "link")}
            args = render_fields(spec.get("args") or {"to": "{address}", "subject": "{title}", "body": "{body}"},
                                 values)
            await self.call_tool(server, tool, args)
            return True, f"sent via MCP {server}.{tool}"
        if "webhook" in route:
            return await self._signed_post(expand_env(str(route["webhook"])), payload, route.get("secret"))
        return False, f"[notify.routes.{c.method}] needs `mcp = {{server, tool, args}}` or `webhook = \"https://...\"`"
