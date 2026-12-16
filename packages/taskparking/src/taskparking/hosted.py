"""Hosted profile: TaskParking over HTTPS, inside the daemon.

One instance serves every kind of client at once:

  /mcp                    MCP (FastMCP streamable HTTP) for Copilot Studio, ChatGPT and any MCP
                          client. Sign-in: API tokens and/or the company identity provider.
  /api/rpc                JSON for laptop fronts ([remote]); API token.
  /relay/jobs             claim (and long-poll for) laptop relay jobs (wakes, desktop toasts); API token.
                          Relays hear about new jobs from the MCP Events type taskparking.relay_job on /mcp.
  /relay/jobs/{id}        the relay reports a job's outcome; API token.
  /webhook/{token}        completes a webhook park (capability URL; optional HMAC signature, or an
                          MCP Events delivery signed with the park's own secret).
  /.well-known/mcp-webhook-receiver.json   MCP Events receiver document ({"receivers": ["/webhook/"]}).
  /healthz                liveness.
  /.well-known/..., /auth/...   OAuth metadata and callback, served by FastMCP when oidc is on.

Every tool and route acts only on the caller's own parks (tenant + user).
Put TLS in front (Caddy, nginx, a cloud load balancer) and bind 127.0.0.1.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import logging
import math
import os
from itertools import chain
from typing import TYPE_CHECKING, Any

from taskparking import __version__
from taskparking.config import Config
from taskparking.contacts import ContactsError
from taskparking.handoff import HandoffError
from taskparking.hosted_auth import AuthMode, build_auth, hosted_auth_mode, mcp_identity
from taskparking.identity import AccessDenied, Identity, IdentityError, StoredTokens, bearer, check_remote_tenant
from taskparking.wakers.httppost import LOCAL_HOSTS, absolute_http_url
from taskparking.webhook_receiver import WELL_KNOWN_BODY, WELL_KNOWN_PATH, process_delivery

if TYPE_CHECKING:  # pragma: no cover
    from taskparking.daemon import Daemon

log = logging.getLogger("taskparking.hosted")

# What a laptop front may ask for over /api/rpc (never admin methods like shutdown or notify_test).
RPC_METHODS = {"park", "call", "park_note", "wait", "resume", "list", "cancel", "retry_wake", "answer",
               "notifications", "whoami", "ping"}


class RequestBodyError(ValueError):
    def __init__(self, status: int, message: str):
        self.status = status
        super().__init__(message)


async def read_body(request: Any, limit: int) -> bytearray:
    from starlette.requests import ClientDisconnect

    length = request.headers.get("content-length")
    if length is not None:
        if not length.isascii() or not length.isdecimal():
            raise RequestBodyError(400, "invalid Content-Length")
        # Compare as decimal text before converting any potentially long HTTP header to int.
        digits = length.lstrip("0") or "0"
        maximum = str(limit)
        if (len(digits), digits) > (len(maximum), maximum):
            raise RequestBodyError(413, "body too large")
    body = bytearray()
    try:
        async for part in request.stream():
            if len(body) + len(part) > limit:
                raise RequestBodyError(413, "body too large")
            body.extend(part)
    except ClientDisconnect:
        raise RequestBodyError(400, "incomplete request body") from None
    return body


def validate_json(value: Any) -> None:
    """Reject values that can't be stored or sent back as strict UTF-8 JSON."""
    pending = [iter((value,))]
    while pending:
        for item in pending[-1]:
            if isinstance(item, dict):
                pending.append(chain(item.keys(), item.values()))
                break
            if isinstance(item, (list, tuple)):
                pending.append(iter(item))
                break
            if isinstance(item, float) and not math.isfinite(item):
                raise ValueError("JSON numbers must be finite")
            if isinstance(item, str):
                item.encode("utf-8")
        else:
            pending.pop()


def load_json(raw: bytes | bytearray) -> Any:
    try:
        body = json.loads(raw.decode("utf-8"))
        validate_json(body)
    except (ValueError, RecursionError):
        raise RequestBodyError(400, "body must be valid JSON with finite numbers") from None
    return body


def finite_number(value: Any, field: str, *, multiplier: float = 1) -> float:
    try:
        number = float(value)
        if math.isfinite(number * multiplier):
            return number
    except (ValueError, TypeError, OverflowError):
        pass
    raise ValueError(f"{field} must be a finite number")


def validate_params(method: str, params: dict[str, Any]) -> None:
    validate_json(params)
    if method == "park":
        if (expiry := params.get("expires_in_hours")) is not None:
            if type(expiry) not in (int, float):
                raise ValueError("expires_in_hours must be a finite number")
            finite_number(expiry, "expires_in_hours", multiplier=3600)
        wait_on = params.get("wait_on")
        if not isinstance(wait_on, dict):
            raise ValueError("wait_on must be an object")
        if "poll_interval_s" in wait_on:
            finite_number(wait_on["poll_interval_s"], "wait_on.poll_interval_s")
        if str(wait_on.get("kind", "")).lower() == "timer":
            for name in ("wake_at", "in_seconds"):
                if name in wait_on:
                    finite_number(wait_on[name], f"wait_on.{name}")
                    break
    elif method == "wait" and "max_seconds" in params:
        finite_number(params["max_seconds"], "max_seconds")
    elif method == "call" and "inline_wait_s" in params:
        finite_number(params["inline_wait_s"], "inline_wait_s")


def error_status(e: BaseException) -> tuple[int, str]:
    """Map daemon exceptions to an HTTP status and a message safe to show the caller."""
    if isinstance(e, KeyError):
        return 404, str(e.args[0]) if e.args else "not found"
    if isinstance(e, IdentityError):
        return 403, str(e)
    if isinstance(e, (ValueError, HandoffError, ContactsError, TypeError)):
        return 400, str(e)
    return 500, f"internal error ({type(e).__name__}); see the TaskParking log"


async def rpc_dispatch(daemon: "Daemon", identity: Identity, body: Any) -> tuple[int, dict[str, Any]]:
    """POST /api/rpc body -> (status, reply). Identity always comes from the token, never the body."""
    if not isinstance(body, dict) or not isinstance(body.get("method"), str):
        return 400, {"ok": False, "error": "body must be {\"method\": ..., \"params\": {...}}"}
    method = body["method"]
    params = body.get("params", {})
    if method not in RPC_METHODS:
        return 400, {"ok": False, "error": f"unknown method {method!r}"}
    if not isinstance(params, dict):
        return 400, {"ok": False, "error": "params must be an object"}
    params = {k: v for k, v in params.items() if k not in ("identity", "tenant", "user")}
    try:
        validate_params(method, params)
        if method == "ping":
            result: Any = {"version": __version__, "hosted": True, "you": identity.public()}
        else:
            result = await getattr(daemon, method)(**params, identity=identity)
    except Exception as e:  # noqa: BLE001
        code, msg = error_status(e)
        if code == 500:
            log.exception("rpc %s failed", method)
        return code, {"ok": False, "error": msg, "type": type(e).__name__}
    return 200, {"ok": True, "result": result}


class HostedRoutes:
    """The non-MCP routes, as plain async handlers (testable without FastMCP)."""

    def __init__(self, daemon: "Daemon", cfg: Config, tokens: StoredTokens):
        self.daemon = daemon
        self.cfg = cfg
        self.tokens = tokens

    def identity(self, request: Any) -> Identity | None:
        return self.tokens.verify(bearer(request.headers.get("authorization")))

    @staticmethod
    def _json(code: int, body: Any) -> Any:
        from starlette.responses import JSONResponse

        return JSONResponse(body, status_code=code, headers={"Cache-Control": "no-store"})

    async def healthz(self, request: Any) -> Any:
        return self._json(200, {"ok": True, "version": __version__})

    async def webhook(self, request: Any) -> Any:
        token = request.path_params["token"]
        try:
            raw = bytes(await read_body(request, self.cfg.hosted.max_body_bytes))
            if raw:
                load_json(raw)  # Check the original bytes; webhook signatures still use the raw body.
        except RequestBodyError as exc:
            return self._json(exc.status, {"error": str(exc)})
        signature = request.headers.get("x-taskparking-signature")
        code, body = await process_delivery(self.cfg.webhook_receiver.secret, self.daemon.deliver_webhook,
                                            self.daemon._webhook_status, token, raw,
                                            signature if signature and signature.isascii() else None,
                                            request.url.query, headers=dict(request.headers),
                                            park_secret=self.daemon._webhook_secret,
                                            require_signature=self.cfg.webhook_receiver.require_signature)
        return self._json(code, body)

    async def well_known_receiver(self, request: Any) -> Any:
        return self._json(200, WELL_KNOWN_BODY)

    async def rpc(self, request: Any) -> Any:
        ident = self.identity(request)
        if ident is None:
            return self._json(401, {"ok": False, "error": "missing or invalid API token"})
        try:
            body = load_json(await read_body(request, self.cfg.hosted.max_body_bytes))
        except RequestBodyError as exc:
            return self._json(exc.status, {"ok": False, "error": str(exc)})
        code, reply = await rpc_dispatch(self.daemon, ident, body)
        return self._json(code, reply)

    async def relay_jobs(self, request: Any) -> Any:
        ident = self.identity(request)
        if ident is None:
            return self._json(401, {"error": "missing or invalid API token"})
        try:
            wait = finite_number(request.query_params.get("wait", "25"), "wait")
            out = await self.daemon.relay_poll(request.query_params.get("machine", ""), wait, identity=ident)
        except Exception as e:  # noqa: BLE001
            code, msg = error_status(e)
            return self._json(code, {"error": msg})
        return self._json(200, out)

    async def relay_done(self, request: Any) -> Any:
        ident = self.identity(request)
        if ident is None:
            return self._json(401, {"error": "missing or invalid API token"})
        try:
            body = load_json(await read_body(request, self.cfg.hosted.max_body_bytes))
            if not isinstance(body, dict) or type(body.get("ok")) is not bool:
                raise RequestBodyError(400, "relay report needs a boolean ok field")
            out = await self.daemon.relay_done(request.path_params["job_id"], body["ok"],
                                               body.get("report"), identity=ident)
        except RequestBodyError as exc:
            return self._json(exc.status, {"error": str(exc)})
        except Exception as e:  # noqa: BLE001
            code, msg = error_status(e)
            return self._json(code, {"error": msg})
        return self._json(200, out)

    def routes(self) -> list[Any]:
        from starlette.routing import Route

        return [
            Route("/healthz", self.healthz, methods=["GET", "HEAD"]),
            Route("/webhook/{token}", self.webhook, methods=["POST"]),
            Route(WELL_KNOWN_PATH, self.well_known_receiver, methods=["GET", "HEAD"]),
            Route("/api/rpc", self.rpc, methods=["POST"]),
            Route("/relay/jobs", self.relay_jobs, methods=["GET"]),
            Route("/relay/jobs/{job_id}", self.relay_done, methods=["POST"]),
        ]


# -- MCP (FastMCP) --------------------------------------------------------------------


def build_mcp(daemon: "Daemon", cfg: Config, tokens: StoredTokens, mode: AuthMode | None = None) -> Any:
    """The MCP connector. Same tools as the local front, minus local-only bits, scoped to the
    signed-in caller."""
    from fastmcp import FastMCP
    from fastmcp.exceptions import ToolError

    from taskparking.instructions import HOSTED_INSTRUCTIONS, RESUME_PROMPT

    if mode is None:
        mode = hosted_auth_mode(cfg.hosted)
    auth = build_auth(cfg, tokens, mode)
    mcp = FastMCP("taskparking", instructions=HOSTED_INSTRUCTIONS, version=__version__, auth=auth)
    anonymous = (Identity(check_remote_tenant(cfg.hosted.default_tenant), "anonymous", source="anonymous")
                 if mode is AuthMode.NONE else None)

    def who() -> Identity:
        if anonymous is not None:
            return anonymous
        from fastmcp.server.dependencies import get_access_token

        tok = get_access_token()
        if tok is None:
            raise ToolError("not signed in")
        try:
            return mcp_identity(tok, cfg.hosted, tokens, mode)
        except IdentityError as e:
            raise ToolError(str(e)) from e

    async def run(method: str, **params: Any) -> Any:
        ident = who()
        try:
            validate_params(method, params)
            return await getattr(daemon, method)(**params, identity=ident)
        except Exception as e:  # noqa: BLE001
            code, msg = error_status(e)
            if code == 500:
                log.exception("tool %s failed", method)
            raise ToolError(msg) from e

    @mcp.tool
    async def park(handoff: str, wait_on: dict[str, Any], label: str | None = None,
                   notify: list[str] | None = None, waker: str | None = None,
                   expires_in_hours: float | None = None) -> dict[str, Any]:
        """Park the current work until `wait_on` completes, then stop.

        handoff: the note a new chat, another agent, or a person needs to continue (template in the server instructions).
        wait_on: {"kind": "webhook"} (reply has webhook_url to give the service, and `callback` values for a
        start tool that takes callback_url and callback_secret) or {"kind": "timer", "in_seconds": N}.
        label: a few words the user will recognise in a notification.
        notify: contact ids to tell (default: the user). waker: a target name from parking_status, or "notify".
        """
        return await run("park", handoff=handoff, wait_on=wait_on, origin={"agent": "unknown"}, waker=waker,
                         expires_in_hours=expires_in_hours, label=label, notify=notify)

    @mcp.tool
    async def call(server: str, tool: str, args: dict[str, Any] | None = None, handoff: str | None = None,
                   label: str | None = None, waker: str | None = None, inline_wait_s: float = 20.0) -> dict[str, Any]:
        """Call a tool on an upstream server the administrator made available (see parking_status), waiting
        inline first and parking it (needs `handoff`) if it runs long."""
        return await run("call", server=server, tool=tool, args=args or {}, handoff=handoff,
                         origin={"agent": "unknown"}, waker=waker, inline_wait_s=inline_wait_s, label=label)

    @mcp.tool
    async def wait(parked_id: str, max_seconds: float = 30) -> dict[str, Any]:
        """Wait up to max_seconds (capped at 45) for one of your parked items."""
        return await run("wait", parked_id=parked_id, max_seconds=max_seconds)

    @mcp.tool
    async def resume(parked_id: str) -> dict[str, Any]:
        """Get the handoff note, status and result of one of your parked items so you can continue the work."""
        return await run("resume", parked_id=parked_id)

    @mcp.tool
    async def park_note(parked_id: str, handoff: str) -> dict[str, Any]:
        """Replace the handoff note of one of your parks."""
        return await run("park_note", parked_id=parked_id, handoff=handoff)

    @mcp.tool
    async def answer(parked_id: str, responses: dict[str, Any]) -> dict[str, Any]:
        """Answer a question an upstream task asked (status input_required), then stop."""
        return await run("answer", parked_id=parked_id, responses=responses)

    @mcp.tool
    async def list_parked(status: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        """Your parked items, newest first ("what's waiting for me?"). Filter by status: waiting, done, failed, ..."""
        return await run("list", status=status, limit=limit)

    @mcp.tool
    async def cancel_parked(parked_id: str) -> dict[str, Any]:
        """Cancel one of your active waits. Does not stop an in-progress wake."""
        return await run("cancel", parked_id=parked_id)

    @mcp.tool
    async def parking_status() -> dict[str, Any]:
        """Who you are signed in as, the wake targets and contact ids you can use, and the server version."""
        ident = who()
        out: dict[str, Any] = {"you": ident.public(), "version": __version__,
                               "wakers": ["notify"], "contacts": ["me"]}
        try:
            settings = daemon.tenants.get(ident.tenant, ident.user)
            out["wakers"] += sorted(settings.targets)
            out["contacts"] = settings.contacts.known_ids()
            out["notify_routes"] = sorted(settings.routes)
        except Exception as e:  # noqa: BLE001
            out["warning"] = f"settings unreadable: {e}"
        out["ticket_upstreams"] = list(cfg.hosted.ticket_upstreams)
        return out

    @mcp.prompt(name="resume")
    def resume_prompt(parked_id: str) -> str:
        """Resume a parked item by id."""
        return RESUME_PROMPT.format(parked_id=parked_id)

    # MCP Events: laptop relays learn about queued jobs from the taskparking.relay_job event type.
    from taskparking.relay_events import add_relay_events

    add_relay_events(mcp, daemon, cfg.hosted.relay_event_poll_ms, who)
    return mcp


class AccountTokenGuard:
    """Distinguish a known denied API token from an unknown one before MCP auth."""

    def __init__(self, app: Any, *, paths: set[str], tokens: StoredTokens):
        self.app, self.paths, self.tokens = app, paths, tokens

    async def __call__(self, scope, receive, send) -> None:
        from starlette.datastructures import Headers

        path = scope.get("path", "").rstrip("/")
        if scope["type"] == "http" and (path in self.paths or path.startswith("/relay/jobs/")):
            try:
                self.tokens.verify(bearer(Headers(scope=scope).get("authorization")), record_use=False)
            except AccessDenied as exc:
                await HostedRoutes._json(403, {"error": str(exc)})(scope, receive, send)
                return
        await self.app(scope, receive, send)


class LocalHostedGuard:
    """Prevent normal public proxy traffic or browser origins on the no-auth listener."""

    def __init__(self, app: Any):
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        from starlette.datastructures import Headers

        if scope["type"] == "http":
            headers = Headers(scope=scope)
            hosts = headers.getlist("host")
            origins = headers.getlist("origin")
            try:
                address = ipaddress.ip_address(scope["client"][0])
                host = absolute_http_url("http://" + hosts[0])
                origin = absolute_http_url(origins[0]) if origins else None
                allowed = (address.is_loopback and len(hosts) == 1 and len(origins) <= 1
                           and host.hostname in LOCAL_HOSTS and not host.path and not host.query
                           and (origin is None or (origin.hostname in LOCAL_HOSTS and not origin.path
                                                   and not origin.query))
                           and not any(k == "forwarded" or k.startswith("x-forwarded-") for k in headers))
            except (ValueError, KeyError, TypeError, IndexError):
                allowed = False
            if not allowed:
                await HostedRoutes._json(403, {"error": 'auth = "none" requires a direct loopback request'})(
                    scope, receive, send)
                return
        await self.app(scope, receive, send)


class AuthenticatedAccountGuard:
    """Runs after MCP's authentication backend, including for OIDC callers."""

    def __init__(self, app: Any, *, cfg: Config, path: str, tokens: StoredTokens, mode: AuthMode,
                 required_scopes: list[str]):
        self.app, self.cfg, self.path = app, cfg, path
        self.tokens, self.mode, self.required_scopes = tokens, mode, required_scopes

    async def __call__(self, scope, receive, send) -> None:
        from fastmcp.server.dependencies import get_access_token

        if scope["type"] == "http" and scope["path"] == self.path:
            token = get_access_token()
            # FastMCP supplies its own incorrect-scope/missing-token response. Do not
            # enroll an account until the credential satisfies the MCP route's scopes.
            if token is not None and all(scope_name in token.scopes for scope_name in self.required_scopes):
                try:
                    mcp_identity(token, self.cfg.hosted, self.tokens, self.mode, enroll=True)
                except IdentityError as exc:
                    await HostedRoutes._json(403, {"error": str(exc)})(scope, receive, send)
                    return
        await self.app(scope, receive, send)


def check_hosted_config(cfg: Config) -> AuthMode:
    mode = hosted_auth_mode(cfg.hosted)
    if not cfg.hosted.mcp_path.startswith("/"):
        raise RuntimeError("[hosted].mcp_path must start with /")
    if type(cfg.hosted.max_body_bytes) is not int or cfg.hosted.max_body_bytes <= 0:
        raise RuntimeError("[hosted].max_body_bytes must be a positive integer")
    return mode


def build_app(daemon: "Daemon", cfg: Config, tokens: StoredTokens | None = None, with_mcp: bool = True) -> Any:
    from starlette.applications import Starlette
    from starlette.middleware import Middleware
    from starlette.routing import Mount, Route

    from taskparking.admin import AdminAPI, AdminGate, reply

    mode = check_hosted_config(cfg)
    middleware = [Middleware(AdminGate, cfg=cfg.hosted.admin)]
    if mode is AuthMode.NONE:
        middleware.insert(0, Middleware(LocalHostedGuard))
    if tokens is None:
        tokens = StoredTokens(daemon.store, daemon.clock.now)
        tokens.import_legacy(cfg.tokens_path)
    paths = {"/api/rpc", "/relay/jobs"}
    if with_mcp and mode.tokens:
        paths.add(cfg.hosted.mcp_path.rstrip("/"))
    middleware.append(Middleware(AccountTokenGuard, paths=paths, tokens=tokens))
    routes = HostedRoutes(daemon, cfg, tokens).routes()
    if cfg.hosted.admin.enabled:
        # Fail at startup on invalid admin configuration rather than on the first request.
        AdminGate(None, cfg=cfg.hosted.admin)
        routes.extend(AdminAPI(daemon).routes())

        async def unknown_admin(request):
            return reply({"error": "not found"}, 404)

        routes.extend([Route("/admin", unknown_admin), Route("/admin/{rest:path}", unknown_admin)])
    lifespan = None
    if with_mcp:
        mcp = build_mcp(daemon, cfg, tokens, mode)
        mcp_middleware = []
        if mode is not AuthMode.NONE:
            mcp_middleware.append(Middleware(AuthenticatedAccountGuard, cfg=cfg, path=cfg.hosted.mcp_path,
                                             tokens=tokens, mode=mode, required_scopes=mcp.auth.required_scopes or []))
        mcp_app = mcp.http_app(path=cfg.hosted.mcp_path, stateless_http=cfg.hosted.stateless_http,
                               max_request_body_size=cfg.hosted.max_body_bytes, middleware=mcp_middleware)
        routes.append(Mount("", app=mcp_app))  # last: /mcp, /.well-known/*, /auth/* (FastMCP's own paths)
        # FastMCP's session manager must start with the app (its http_app exposes .lifespan)
        lifespan = getattr(mcp_app, "lifespan", None) or mcp_app.router.lifespan_context
    async def denied(request, exc):
        return HostedRoutes._json(403, {"error": str(exc)})

    return Starlette(routes=routes, lifespan=lifespan, middleware=middleware, exception_handlers={AccessDenied: denied})


def _server_class() -> Any:
    import uvicorn

    class _Server(uvicorn.Server):
        @contextlib.contextmanager
        def capture_signals(self):  # type: ignore[override]
            # The daemon owns SIGINT/SIGTERM and stops us via should_exit.
            yield

    return _Server


class HostedServer:
    def __init__(self, daemon: "Daemon", cfg: Config, with_mcp: bool = True):
        self.daemon = daemon
        self.cfg = cfg
        self.with_mcp = with_mcp
        self._server: Any = None
        self._task: asyncio.Task[Any] | None = None
        self.port: int | None = None

    @property
    def base_url(self) -> str:
        if self.cfg.hosted.public_url:
            return self.cfg.hosted.public_url.rstrip("/")
        host = self.cfg.hosted.host
        return f"http://{f'[{host}]' if ':' in host else host}:{self.port or self.cfg.hosted.port}"

    def check(self) -> AuthMode:
        return check_hosted_config(self.cfg)

    async def start(self) -> None:
        import uvicorn
        from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

        mode = self.check()
        app = build_app(self.daemon, self.cfg, with_mcp=self.with_mcp)
        proxied = ProxyHeadersMiddleware(app, trusted_hosts=os.getenv("FORWARDED_ALLOW_IPS", "127.0.0.1,::1"))

        async def dispatch(scope, receive, send):
            path = scope.get("path", "")
            use_proxy = mode is not AuthMode.NONE and path != "/admin" and not path.startswith("/admin/")
            await (proxied if use_proxy else app)(scope, receive, send)

        config = uvicorn.Config(dispatch, host=self.cfg.hosted.host, port=self.cfg.hosted.port, lifespan="on",
                                log_level="warning", proxy_headers=False, access_log=False)
        self._server = _server_class()(config)
        self._task = asyncio.create_task(self._server.serve())
        for _ in range(200):
            if self._server.started:
                break
            if self._task.done():
                self._task.result()  # raises the startup error
                raise RuntimeError("hosted server exited during startup")
            await asyncio.sleep(0.05)
        else:
            raise RuntimeError("hosted server did not start within 10 s")
        try:
            self.port = self._server.servers[0].sockets[0].getsockname()[1]
        except (AttributeError, IndexError):
            self.port = self.cfg.hosted.port
        log.info("hosted TaskParking listening on %s:%s (public: %s, mcp: %s)", self.cfg.hosted.host, self.port,
                 self.base_url, self.cfg.hosted.mcp_path if self.with_mcp else "off")

    async def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=10)
            except (asyncio.TimeoutError, Exception):  # noqa: BLE001
                self._task.cancel()
            self._task = None
