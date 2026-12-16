"""Tell people about parks: after every wake attempt, and when a park needs a human.

Messages are pointers, never results: which park, what happened, and how to
continue ("tell your agent: resume P-..."). The result and the handoff note
stay behind TaskParking's sign-in.

Delivery per contact method:
  log       daemon log only
  desktop   a desktop toast (locally), or a toast on the user's laptop through
            their relay (hosted)
  slack     POST to a Slack incoming-webhook URL (the contact's address)
  webhook   optionally signed POST to the contact's address (route it to Power Automate,
            Zapier, n8n, ... for anything else)
  anything else (email, teams, sms, ...): through [notify.routes.<method>]:
            an MCP tool you already have (e.g. a mail server's send tool), or a
            webhook. TaskParking never sends email itself.

Delivery outcomes are logged when the park still exists and the store is
available. Relay notifications remain queued until the relay reports or the job
times out. Notification failures never change a park's status.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Literal

from taskparking import models
from taskparking.config import Config, expand_env, require_secret
from taskparking.contacts import (
    BUILTIN_IDS,
    BUILTIN_METHODS,
    Contact,
    ContactsError,
    validate_route,
)
from taskparking.models import Parked
from taskparking.store import Store
from taskparking.tenants import TenantSettings, Tenants
from taskparking.wakers.httppost import post_json
from taskparking.wakers.webhook import sign as sign

log = logging.getLogger("taskparking.notify")

# call_tool(server, tool, args) -> result; raises on failure. The daemon passes its upstream manager.
CallTool = Callable[[str, str, dict[str, Any]], Awaitable[Any]]

RELAY_SEEN_WITHIN_S = 7 * 24 * 3600
DELIVERY_TIMEOUT_S = 120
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


@dataclass(frozen=True)
class Delivery:
    state: Literal["delivered", "failed", "queued"]
    detail: str
    relay_job_id: str | None = None

    @property
    def ok(self) -> bool:
        return self.state == "delivered"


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
        lines.append(
            f"Fix the credentials for {p.upstream_server or 'the upstream server'}, then tell your agent: "
            f"resume {p.id}"
        )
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
    def __init__(
        self,
        cfg: Config,
        store: Store,
        tenants: Tenants,
        call_tool: CallTool | None = None,
        now: Callable[[], float] = time.time,
        desktop: Callable[[str, str], Awaitable[bool]] | None = None,
    ):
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

    def bind_destinations(
        self, p: Parked, settings: TenantSettings | None
    ) -> dict[str, str]:
        if settings is None:
            return {}
        ids = p.notify if p.notify is not None else settings.notify_default
        return {
            key: self._destination_binding(c, settings)
            for key, c in self._destinations(p, ids, settings).items()
        }

    async def notify(self, p: Parked, event: str) -> dict[str, Any]:
        """Report outcomes, skips or errors without changing the park."""
        try:
            return await self._notify(p, event)
        except Exception as e:  # noqa: BLE001 — notifications must never break the watcher
            log.warning("notifications for %s (%s) failed: %s", p.id, event, e)
            return {"event": event, "error": f"{type(e).__name__}: {e}"}

    async def _notify(self, p: Parked, event: str) -> dict[str, Any]:
        settings = self.tenants.get(p.tenant, p.user_id)
        if event not in settings.notify_on:
            return {"event": event, "skipped": "event not in [notify].on"}
        ids = p.notify if p.notify is not None else settings.notify_default
        return await self._send(p, event, list(ids), settings, record=True)

    async def send_test(
        self, tenant: str, ids: list[str] | None = None
    ) -> dict[str, Any]:
        """`taskparking notify-test`: send a sample message to contact ids (default: [notify].default).
        Uses a throwaway park id; hosted desktop delivery needs a real user's park."""
        settings = self.tenants.get(tenant)
        ids = settings.contacts.validate_ids(
            ids if ids is not None else settings.notify_default
        )
        if (
            tenant != models.LOCAL_TENANT
            and "me" in settings.contacts.expand(ids)
            and "me" not in settings.contacts.contacts
        ):
            raise ContactsError(
                "hosted notify-test has no signed-in recipient for 'me'; choose an explicit contact"
            )
        p = Parked(
            id="P-00000000",
            created_at=self.now(),
            handoff="",
            wait_kind=models.WAIT_TIMER,
            status=models.DONE,
            tenant=tenant,
            label="TaskParking test notification",
            notify=ids,
        )
        return await self._send(p, models.DONE, ids, settings, record=False)

    async def _send(
        self,
        p: Parked,
        event: str,
        ids: list[str],
        settings: TenantSettings,
        record: bool,
    ) -> dict[str, Any]:
        local = p.tenant == models.LOCAL_TENANT
        title, body = message(p, event, local)
        deliveries = []
        contacts = self._destinations(p, ids, settings)
        bindings = p.notify_destinations if record else None
        for key in dict.fromkeys([*contacts, *(bindings or {})]):
            cid, method = key.split(":", 1)
            contact = contacts.get(key)
            if contact is None or (
                bindings is not None
                and bindings.get(key) != self._destination_binding(contact, settings)
            ):
                outcome = Delivery(
                    "failed", "notification destination changed or was removed"
                )
            elif not record and not local and method == "desktop":
                outcome = Delivery(
                    "failed",
                    "hosted desktop delivery requires a park owned by the recipient",
                )
            else:
                try:
                    async with asyncio.timeout(DELIVERY_TIMEOUT_S):
                        outcome = await self._deliver(
                            contact, p, event, title, body, settings
                        )
                except TimeoutError:
                    outcome = Delivery(
                        "failed",
                        f"delivery not confirmed within {DELIVERY_TIMEOUT_S:g}s",
                    )
            delivery = {
                "contact": cid,
                "method": method,
                "ok": outcome.ok,
                "state": outcome.state,
                "detail": outcome.detail,
            }
            if outcome.relay_job_id is not None:
                delivery["relay_job_id"] = outcome.relay_job_id
            deliveries.append(delivery)
            if not record or outcome.state == "queued":
                continue  # queued relay notifications are already logged with the job
            try:
                self.store.log_notification(
                    p.id,
                    self.now(),
                    event,
                    cid,
                    method,
                    outcome.ok,
                    outcome.detail,
                    require_park=True,
                )
            except Exception as e:  # noqa: BLE001
                log.warning("could not record notification for %s: %s", p.id, e)
        if deliveries and all(d["state"] == "failed" for d in deliveries):
            log.warning(
                "park %s (%s): no notification was delivered: %s",
                p.id,
                event,
                deliveries,
            )
        return {"event": event, "deliveries": deliveries}

    # -- contacts ------------------------------------------------------------------

    def _destinations(
        self, p: Parked, ids: list[str], settings: TenantSettings
    ) -> dict[str, Contact]:
        return {
            f"{cid}:{c.method}": c
            for cid in settings.contacts.expand(ids)
            for c in self._resolve(cid, p, settings)
        }

    def _destination_binding(self, c: Contact, settings: TenantSettings) -> str:
        route = (
            settings.routes.get(c.method, {}) if c.method not in BUILTIN_METHODS else {}
        )
        fallback_secret = (
            self.cfg.notify.webhook_secret
            if c.method == "webhook" or ("webhook" in route and not route.get("secret"))
            else None
        )
        return self.store.destination_fingerprint(
            "notification v1",
            c.method,
            c.name,
            c.address,
            expand_env(c.address),
            settings.route_binding(c.method, self.store) if route else None,
            fallback_secret,
            expand_env(fallback_secret),
        )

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
            out.append(
                Contact("me", "desktop")
            )  # delivered only if the user runs a relay
            return out
        assert cid not in BUILTIN_IDS
        return [
            Contact(cid, "log")
        ]  # unknown here (contacts file changed since the park); log it

    # -- delivery ------------------------------------------------------------------

    async def _deliver(
        self,
        c: Contact,
        p: Parked,
        event: str,
        title: str,
        body: str,
        settings: TenantSettings,
    ) -> Delivery:
        try:
            if c.method == "log":
                log.info("%s | %s", title, body.replace("\n", " | "))
                return Delivery("delivered", "logged")
            if c.method == "desktop":
                return await self._desktop(p, title, body, event, c.id)
            if c.method == "slack":
                url = expand_env(c.address or "")
                if not url:
                    return Delivery("failed", "slack address expands to empty")
                await post_json(
                    url,
                    {"text": f"*{title}*\n{body}"},
                    retries=self.cfg.wakers.retries,
                    backoff_s=self.cfg.wakers.retry_backoff_s,
                )
                return Delivery("delivered", "posted")
            payload = self._payload(c, p, event, title, body)
            if c.method == "webhook":
                return await self._signed_post(
                    expand_env(c.address or ""), payload, None
                )
            route = settings.routes.get(c.method)
            if route is None:
                return Delivery(
                    "failed",
                    f"no [notify.routes.{c.method}] configured; "
                    f"TaskParking doesn't send {c.method} itself",
                )
            return await self._route(route, c, payload)
        except Exception as e:  # noqa: BLE001
            return Delivery("failed", f"{type(e).__name__}: {e}"[:500])

    def _payload(
        self, c: Contact, p: Parked, event: str, title: str, body: str
    ) -> dict[str, Any]:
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

    async def _desktop(
        self, p: Parked, title: str, body: str, event: str, contact: str
    ) -> Delivery:
        if p.tenant == models.LOCAL_TENANT and not p.origin_machine:
            ok = await self.desktop(title, body)
            return (
                Delivery("delivered", "shown")
                if ok
                else Delivery("failed", "no desktop notifier available here")
            )
        # Hosted (or a laptop's park on a hosted instance): toast through the user's relay.
        now = self.now()
        machines = self.store.relays(p.tenant, p.user_id, now - RELAY_SEEN_WITHIN_S)
        if not machines:
            return Delivery(
                "failed",
                "no relay connected for this user (run `taskparking relay` on the laptop)",
            )
        target = p.origin_machine if p.origin_machine in machines else None
        job, detail = self.store.enqueue_relay_notification(
            p,
            target,
            {"title": title, "body": body},
            event,
            contact,
            now,
        )
        return Delivery(
            "queued",
            detail,
            relay_job_id=job,
        )

    async def _signed_post(
        self, url: str, payload: dict[str, Any], secret_ref: str | None
    ) -> Delivery:
        if not url:
            return Delivery("failed", "webhook address expands to empty")
        body = json.dumps(payload, default=str).encode()
        headers: dict[str, str] = {}
        secret = require_secret(
            secret_ref or self.cfg.notify.webhook_secret, "[notify] webhook secret"
        )
        if secret:
            headers["X-TaskParking-Signature"] = sign(secret, body)
        res = await post_json(
            url,
            None,
            headers,
            body=body,
            retries=self.cfg.wakers.retries,
            backoff_s=self.cfg.wakers.retry_backoff_s,
        )
        return Delivery("delivered", f"HTTP {res.status}")

    async def _route(
        self, route: dict[str, Any], c: Contact, payload: dict[str, Any]
    ) -> Delivery:
        from taskparking.stored_targets import StoredDestination

        validate_route(c.method, route)
        stored = route.get("_stored")
        if isinstance(stored, StoredDestination):
            spec = stored.spec()
            body = json.dumps(payload, default=str).encode()
            headers = {}
            if secret := spec.get("secret"):
                headers["X-TaskParking-Signature"] = sign(secret, body)
            res = await stored.post(spec["url"], None, headers, body=body)
            return Delivery("delivered", f"HTTP {res.status}")
        if "mcp" in route:
            spec = route["mcp"]
            server, tool = spec["server"], spec["tool"]
            if self.call_tool is None:
                return Delivery(
                    "failed", "MCP routes are not available in this process"
                )
            values = {
                k: str(payload.get(k, ""))
                for k in (
                    "address",
                    "name",
                    "title",
                    "body",
                    "park_id",
                    "event",
                    "label",
                    "link",
                )
            }
            args = render_fields(
                spec.get(
                    "args", {"to": "{address}", "subject": "{title}", "body": "{body}"}
                ),
                values,
            )
            await self.call_tool(server, tool, args)
            return Delivery("delivered", f"sent via MCP {server}.{tool}")
        return await self._signed_post(
            expand_env(route["webhook"]), payload, route.get("secret")
        )
