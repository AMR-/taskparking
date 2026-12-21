"""Opt-in management API for operators on the internal network."""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import logging
import os
import re
import time
from dataclasses import asdict
from typing import TYPE_CHECKING

from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from taskparking import models
from taskparking.config import HostedAdminConfig
from taskparking.contacts import Contact
from taskparking.hosted import RequestBodyError, load_json, read_body
from taskparking.identity import StoredTokens, _hash, bearer, check_remote_tenant, check_user
from taskparking.models import Parked
from taskparking.stored_targets import StoredDestination, prepare_target, public_target
from taskparking.wakers.base import WakeContext
from taskparking.wakers.httppost import PostError
from taskparking.wakers.targets import TargetWaker

if TYPE_CHECKING:
    from taskparking.daemon import Daemon

log = logging.getLogger("taskparking.admin")
ADMIN_PREFIX = "tp_admin_"
REQUESTS_PER_MINUTE = 120
ACCOUNT_QUOTAS = {"max_open_parks": 0, "max_park_hours": 1, "max_wake_targets": -1}


def reply(body: dict, status: int = 200, **headers: str) -> JSONResponse:
    return JSONResponse(body, status_code=status, headers={"Cache-Control": "no-store", **headers})


def export_park(park: Parked) -> dict:
    record = asdict(park)
    record.pop("webhook_token")
    record.pop("webhook_secret")
    record.pop("strict_expiry")
    if park.wait_kind == models.WAIT_EVENT:
        record["check_args"].pop("webhook_url", None)
    return {**record, "parked_id": park.id}


class APIError(ValueError):
    def __init__(self, status: int, message: str):
        self.status = status
        super().__init__(message)


class AdminGate:
    """Gate the entire namespace, before routing or any proxy-header rewriting."""

    def __init__(self, app, *, cfg: HostedAdminConfig):
        self.app, self.cfg = app, cfg
        self.token_hash = os.environ.get("TASKPARKING_ADMIN_TOKEN_HASH") or cfg.token_hash
        self.networks = []
        if cfg.enabled:
            if not self.token_hash or not re.fullmatch(r"[a-fA-F0-9]{64}", self.token_hash):
                raise ValueError("[hosted.admin] requires a SHA-256 token_hash or TASKPARKING_ADMIN_TOKEN_HASH")
            self.token_hash = self.token_hash.lower()
            self.networks = [ipaddress.ip_network(cidr) for cidr in cfg.allow_from]
        self.minute = -1
        self.requests = 0

    async def __call__(self, scope, receive, send) -> None:
        path = scope.get("path", "")
        if scope["type"] != "http" or not (path == "/admin" or path.startswith("/admin/")):
            await self.app(scope, receive, send)
            return
        status = 500
        peer = scope.get("client")
        try:
            try:
                address = ipaddress.ip_address(peer[0]) if peer else None
            except ValueError:
                address = None
            if not self.cfg.enabled or address is None or not any(address in net for net in self.networks):
                response = reply({"error": "not found"}, 404)
            else:
                token = bearer(Headers(scope=scope).get("authorization"))
                if not token or not hmac.compare_digest(_hash(token), self.token_hash):
                    response = reply({"error": "missing or invalid admin token"}, 401,
                                     **{"WWW-Authenticate": "Bearer"})
                else:
                    now = int(time.monotonic())
                    if now // 60 != self.minute:
                        self.minute, self.requests = now // 60, 0
                    self.requests += 1
                    if self.requests > REQUESTS_PER_MINUTE:
                        response = reply({"error": "admin rate limit exceeded"}, 429,
                                         **{"Retry-After": str(60 - now % 60)})
                    else:
                        async def record(message):
                            nonlocal status
                            if message["type"] == "http.response.start":
                                status = message["status"]
                            await send(message)

                        await self.app(scope, receive, record)
                        return
            status = response.status_code
            await response(scope, receive, send)
        finally:
            # Method, actual peer and result only; paths, headers, and bodies can contain secrets.
            log.info("admin request method=%s peer=%s status=%s", scope["method"], peer[0] if peer else "-", status)


class AdminAPI:
    def __init__(self, daemon: Daemon):
        self.daemon = daemon
        self.store = daemon.store
        self.cfg = daemon.cfg
        self.now = daemon.clock.now
        self.tokens = StoredTokens(self.store, self.now)

    async def _body(self, request: Request, allowed: set[str], *, empty: bool = False) -> dict:
        try:
            data = await read_body(request, self.cfg.hosted.max_body_bytes)
            body = {} if not data and empty else load_json(data)
        except RequestBodyError as exc:
            raise APIError(exc.status, str(exc)) from None
        if not isinstance(body, dict) or set(body) - allowed:
            raise APIError(400, "unexpected JSON fields")
        return body

    def _owner(self, request: Request) -> tuple[str, str]:
        owner = request.path_params["tenant"], request.path_params["user_id"]
        self._user(*owner)
        return owner

    def _user(self, tenant: str, user_id: str) -> dict:
        user = self.store.get_user(tenant, user_id)
        if user is None:
            raise APIError(404, "user not found")
        return user

    @staticmethod
    def _fields(body: dict) -> dict:
        out = {k: body[k] for k in ("status", "email", *ACCOUNT_QUOTAS) if k in body}
        if "status" in out and out["status"] not in ("active", "suspended"):
            raise APIError(400, "status must be active or suspended")
        if (email := out.get("email")) is not None:
            if (not isinstance(email, str) or len(email) > 320
                    or not re.fullmatch(r"[^@\s]+@[^@\s]+", email)):
                raise APIError(400, "email must be an email address or null")
        for field, minimum in ACCOUNT_QUOTAS.items():
            cap = out.get(field)
            if cap is not None and (type(cap) is not int or not minimum <= cap <= 2**31 - 1):
                raise APIError(400, f"{field} must be an integer from {minimum} to {2**31 - 1} or null")
        return out

    async def create(self, request: Request):
        body = await self._body(request, {"tenant", "user_id", "email", *ACCOUNT_QUOTAS})
        tenant, user = body.get("tenant"), body.get("user_id")
        if (not isinstance(tenant, str) or not isinstance(user, str) or "/" in user or user.strip() in (".", "..")
                or body.get("email") is None):
            raise APIError(400, "tenant, URL-segment user_id and email are required")
        tenant, user = check_remote_tenant(tenant), check_user(user)
        fields = self._fields(body)
        with self.store.transaction():
            self.store.lock_owner(tenant, user)
            if not self.store.create_user(tenant, user, now=self.now(), **fields):
                raise APIError(409, "user already exists")
            token, record = self.tokens.issue(tenant, user)
            account = self._user(tenant, user)
        return reply({"user": account, "token": token, "token_id": record.id}, 201)

    async def get(self, request: Request):
        owner = self._owner(request)
        return reply({"user": self._user(*owner), "tokens": self.store.list_api_tokens(*owner),
                      "counts": self.store.owner_counts(*owner)})

    async def patch(self, request: Request):
        owner = self._owner(request)
        fields = self._fields(await self._body(request, {"status", "email", *ACCOUNT_QUOTAS}))
        with self.store.transaction():
            self.store.lock_owner(*owner)
            self._user(*owner)
            user = self.store.update_user(*owner, **fields)
        return reply({"user": user})

    async def issue(self, request: Request):
        owner = self._owner(request)
        body = await self._body(request, {"label"}, empty=True)
        label = body.get("label")
        if label is not None and (not isinstance(label, str) or len(label) > 256):
            raise APIError(400, "label must be a string of at most 256 characters")
        with self.store.transaction():
            self.store.lock_owner(*owner)
            self._user(*owner)
            token, record = self.tokens.issue(*owner, label=label)
        return reply({"token": token, "token_id": record.id}, 201)

    async def revoke(self, request: Request):
        if not self.tokens.revoke(request.path_params["token_id"]):
            raise APIError(404, "token not found")
        return reply({"revoked": True})

    def _target(self, owner: tuple[str, str], name: str) -> dict | None:
        return next((row for row in self.store.list_targets(*owner) if row["name"] == name), None)

    async def targets(self, request: Request):
        return reply({"targets": [public_target(row) for row in self.store.list_targets(*self._owner(request))]})

    async def put_target(self, request: Request):
        owner = self._owner(request)
        name = request.path_params["name"]
        body = await self._body(request, {"kind", "type", "spec", "secret"})
        existing = self._target(owner, name)
        user = self._user(*owner)
        if body.get("kind") == "target" and self.daemon.wakers.has(name):
            raise APIError(400, "destination name is reserved")
        row = await prepare_target(self.cfg.hosted.targets, *owner, name, body, self.now(), existing)
        with self.store.transaction():
            self.store.lock_owner(*owner)
            if self._user(*owner) != user or self._target(owner, name) != existing:
                raise APIError(409, "account or target changed; retry the request")
            if row["kind"] == "target" and (existing is None or existing["kind"] != "target"):
                limit = user["max_wake_targets"]
                if limit is None:
                    limit = self.cfg.hosted.max_wake_targets
                if limit is not None and limit != -1 and self.store.count_wake_targets(*owner) >= limit:
                    raise APIError(409, f"account has reached its limit of {limit} stored wake targets")
            self.store.put_target(row)
            saved = self._target(owner, name)
        return reply({"target": public_target(saved)}, 200 if existing else 201)

    async def delete_target(self, request: Request):
        owner = self._owner(request)
        with self.store.transaction():
            self.store.lock_owner(*owner)
            if not self.store.delete_target(*owner, request.path_params["name"]):
                raise APIError(404, "destination not found")
        return reply({"deleted": True})

    async def test_target(self, request: Request):
        owner = self._owner(request)
        row = self._target(owner, request.path_params["name"])
        if row is None:
            raise APIError(404, "destination not found")
        p = Parked(id=models.new_id(), created_at=self.now(), handoff="TaskParking destination test.",
                   wait_kind=models.WAIT_TIMER, status=models.DONE, tenant=owner[0], user_id=owner[1],
                   label="TaskParking destination test")
        dest = StoredDestination(row, self.cfg.hosted.targets)
        try:
            if row["kind"] == "notify_route":
                contact = Contact(row["name"], row["name"])
                notifier = self.daemon.notifier
                title = "TaskParking destination test"
                payload = notifier._payload(contact, p, "test", title, title)
                delivery = await notifier._route({"_stored": dest}, contact, payload)
                return reply({"ok": delivery.ok, "detail": delivery.detail}, 200 if delivery.ok else 502)
            waker = TargetWaker(row["name"], {"type": row["type"], "_stored": dest})
            result = await waker.fire(WakeContext(parked=p, outcome=models.DONE, prompt=p.handoff))
            return reply({"ok": True, "status": result["status"]})
        except PostError as exc:
            raise APIError(502, str(exc)) from None

    async def export(self, request: Request):
        owner = self._owner(request)
        return reply({"user": self._user(*owner), "tokens": self.store.list_api_tokens(*owner),
                      "targets": [public_target(row) for row in self.store.list_targets(*owner)],
                      "parks": [export_park(p) for p in self.store.owner_parks(*owner)],
                      "notifications": self.store.owner_notifications(*owner), **self.store.owner_relay_data(*owner)})

    async def delete(self, request: Request):
        owner = self._owner(request)
        parks = self.store.delete_account(*owner)
        if parks is None:
            raise APIError(404, "user not found")
        open_parks = [p for p in parks if p.status in models.ACTIVE | {models.WAKING}]

        async def cleanup(p):
            if p.wait_kind == models.WAIT_EVENT:
                await self.daemon.watcher.end_event_subscription(p)
            await self.daemon.watcher.cancel_upstream_task(p, forget=True)

        pending = [asyncio.create_task(cleanup(p)) for p in open_parks]
        if pending:
            _, unfinished = await asyncio.wait(pending, timeout=5)
        else:
            unfinished = set()
        for task in unfinished:
            task.cancel()
        if unfinished:
            log.warning("admin deletion: %d upstream cancellations timed out", len(unfinished))
        return reply({"deleted": True, "cancelled_parks": len(open_parks), "upstream_timeouts": len(unfinished)})

    async def stats(self, request: Request):
        return reply(self.store.admin_stats(self.now()))

    def routes(self) -> list:
        def route(path, method, handler):
            async def handle(request):
                try:
                    return await handler(request)
                except APIError as exc:
                    return reply({"error": str(exc)}, exc.status)
                except ValueError as exc:
                    return reply({"error": str(exc)}, 400)
                except Exception as exc:  # noqa: BLE001
                    log.error("admin %s failed: %s", handler.__name__, type(exc).__name__)
                    return reply({"error": "internal admin error"}, 500)

            return Route("/admin" + path, handle, methods=[method], name=handler.__name__)

        user = "/users/{tenant}/{user_id}"
        target = user + "/targets/{name}"
        return [
            route("/users", "POST", self.create), route(user, "GET", self.get), route(user, "PATCH", self.patch),
            route(user, "DELETE", self.delete), route(user + "/tokens", "POST", self.issue),
            route("/tokens/{token_id}", "DELETE", self.revoke), route(user + "/targets", "GET", self.targets),
            route(target, "PUT", self.put_target), route(target, "DELETE", self.delete_target),
            route(target + "/test", "POST", self.test_target), route(user + "/export", "GET", self.export),
            route("/stats", "GET", self.stats),
        ]
