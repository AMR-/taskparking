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
import json
import logging
import os
from typing import TYPE_CHECKING, Any

from taskparking import __version__
from taskparking.config import Config
from taskparking.contacts import ContactsError
from taskparking.handoff import HandoffError
from taskparking.identity import AccessDenied, Identity, IdentityError, StoredTokens, bearer, identity_from_claims
from taskparking.webhook_receiver import WELL_KNOWN_BODY, WELL_KNOWN_PATH, process_delivery

if TYPE_CHECKING:  # pragma: no cover
    from taskparking.daemon import Daemon

log = logging.getLogger("taskparking.hosted")

# What a laptop front may ask for over /api/rpc (never admin methods like shutdown or notify_test).
RPC_METHODS = {"park", "call", "park_note", "wait", "resume", "list", "cancel", "retry_wake", "answer",
               "notifications", "whoami", "ping"}
LOCAL_BIND = {"127.0.0.1", "localhost", "::1"}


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
    params = body.get("params") or {}
    if method not in RPC_METHODS:
        return 400, {"ok": False, "error": f"unknown method {method!r}"}
    if not isinstance(params, dict):
        return 400, {"ok": False, "error": "params must be an object"}
    params = {k: v for k, v in params.items() if k not in ("identity", "tenant", "user")}
    try:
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

    async def _body(self, request: Any) -> bytes | None:
        try:
            length = int(request.headers.get("content-length", "0") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > self.cfg.hosted.max_body_bytes:
            return None
        raw = await request.body()
        return raw if len(raw) <= self.cfg.hosted.max_body_bytes else None

    @staticmethod
    def _json(code: int, body: Any) -> Any:
        from starlette.responses import JSONResponse

        return JSONResponse(body, status_code=code, headers={"Cache-Control": "no-store"})

    async def healthz(self, request: Any) -> Any:
        return self._json(200, {"ok": True, "version": __version__})

    async def webhook(self, request: Any) -> Any:
        token = request.path_params["token"]
        if request.headers.get("transfer-encoding", "").lower() == "chunked" and "content-length" not in request.headers:
            return self._json(411, {"error": "chunked bodies not supported; send Content-Length"})
        raw = await self._body(request)
        if raw is None:
            return self._json(413, {"error": f"body larger than {self.cfg.hosted.max_body_bytes} bytes"})
        code, body = await process_delivery(self.cfg.webhook_receiver.secret, self.daemon.deliver_webhook,
                                            self.daemon._webhook_status, token, raw,
                                            request.headers.get("x-taskparking-signature"),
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
        raw = await self._body(request)
        if raw is None:
            return self._json(413, {"ok": False, "error": "body too large"})
        try:
            body = json.loads(raw or b"null")
        except ValueError:
            return self._json(400, {"ok": False, "error": "body must be JSON"})
        code, reply = await rpc_dispatch(self.daemon, ident, body)
        return self._json(code, reply)

    async def relay_jobs(self, request: Any) -> Any:
        ident = self.identity(request)
        if ident is None:
            return self._json(401, {"error": "missing or invalid API token"})
        try:
            wait = float(request.query_params.get("wait", "25"))
            out = await self.daemon.relay_poll(request.query_params.get("machine", ""), wait, identity=ident)
        except Exception as e:  # noqa: BLE001
            code, msg = error_status(e)
            return self._json(code, {"error": msg})
        return self._json(200, out)

    async def relay_done(self, request: Any) -> Any:
        ident = self.identity(request)
        if ident is None:
            return self._json(401, {"error": "missing or invalid API token"})
        raw = await self._body(request)
        if raw is None:
            return self._json(413, {"error": "body too large"})
        try:
            body = json.loads(raw or b"{}")
            out = await self.daemon.relay_done(request.path_params["job_id"], bool(body.get("ok")),
                                               body.get("report"), identity=ident)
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


def build_mcp(daemon: "Daemon", cfg: Config, tokens: StoredTokens) -> Any:
    """The MCP connector. Same tools as the local front, minus local-only bits, scoped to the
    signed-in caller."""
    from fastmcp import FastMCP
    from fastmcp.exceptions import ToolError

    from taskparking.hosted_auth import build_auth
    from taskparking.instructions import HOSTED_INSTRUCTIONS, RESUME_PROMPT

    auth = build_auth(cfg, tokens)
    mcp = FastMCP("taskparking", instructions=HOSTED_INSTRUCTIONS, version=__version__, auth=auth)

    def who() -> Identity:
        if auth is None:  # [hosted].auth = "none": local testing only (start() refuses public binds)
            return Identity(cfg.hosted.default_tenant, "anonymous", source="anonymous")
        from fastmcp.server.dependencies import get_access_token

        tok = get_access_token()
        if tok is None:
            raise ToolError("not signed in")
        try:
            ident = identity_from_claims(getattr(tok, "claims", None) or {}, cfg.hosted)
            if ident.source == "token":
                verified = tokens.verify(tok.token, record_use=False)
                if verified is None:
                    raise AccessDenied("API token is no longer active")
                return verified
            user = daemon.store.get_user(ident.tenant, ident.user)
            if user and user["status"] == "suspended":
                raise AccessDenied("user is suspended")
            return ident
        except IdentityError as e:
            raise ToolError(str(e)) from e

    async def run(method: str, **params: Any) -> Any:
        ident = who()
        try:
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


class AuthenticatedAccountGuard:
    """Runs after MCP's authentication backend, including for OIDC callers."""

    def __init__(self, app: Any, *, daemon: "Daemon", path: str):
        self.app, self.daemon, self.path = app, daemon, path

    async def __call__(self, scope, receive, send) -> None:
        from fastmcp.server.dependencies import get_access_token

        if scope["type"] == "http" and scope["path"] == self.path:
            token = get_access_token()
            if token is not None:
                try:
                    ident = identity_from_claims(getattr(token, "claims", None) or {}, self.daemon.cfg.hosted)
                except IdentityError as exc:
                    await HostedRoutes._json(403, {"error": str(exc)})(scope, receive, send)
                    return
                user = self.daemon.store.get_user(ident.tenant, ident.user)
                if user and user["status"] == "suspended":
                    await HostedRoutes._json(403, {"error": "user is suspended"})(scope, receive, send)
                    return
        await self.app(scope, receive, send)


def build_app(daemon: "Daemon", cfg: Config, tokens: StoredTokens | None = None, with_mcp: bool = True) -> Any:
    from starlette.applications import Starlette
    from starlette.middleware import Middleware
    from starlette.routing import Mount, Route

    from taskparking.admin import AdminAPI, AdminGate, reply

    middleware = [Middleware(AdminGate, cfg=cfg.hosted.admin)]
    if tokens is None:
        tokens = StoredTokens(daemon.store, daemon.clock.now)
        tokens.import_legacy(cfg.tokens_path)
    paths = {"/api/rpc", "/relay/jobs"}
    if with_mcp and "tokens" in cfg.hosted.auth.lower():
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
        mcp = build_mcp(daemon, cfg, tokens)
        mcp_app = mcp.http_app(path=cfg.hosted.mcp_path, stateless_http=cfg.hosted.stateless_http,
                               middleware=[Middleware(AuthenticatedAccountGuard, daemon=daemon,
                                                      path=cfg.hosted.mcp_path)])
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
        return f"http://{self.cfg.hosted.host}:{self.port or self.cfg.hosted.port}"

    def check(self) -> None:
        h = self.cfg.hosted
        if h.auth.strip().lower() == "none" and h.host not in LOCAL_BIND:
            raise RuntimeError("[hosted].auth = \"none\" is only allowed with host = \"127.0.0.1\"")
        if not h.mcp_path.startswith("/"):
            raise RuntimeError("[hosted].mcp_path must start with /")
        if h.public_url and not (h.public_url.startswith("https://") or h.host in LOCAL_BIND):
            log.warning("[hosted].public_url is not https; tokens and webhook URLs would travel in clear text")

    async def start(self) -> None:
        import uvicorn
        from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

        self.check()
        app = build_app(self.daemon, self.cfg, with_mcp=self.with_mcp)
        proxied = ProxyHeadersMiddleware(app, trusted_hosts=os.getenv("FORWARDED_ALLOW_IPS", "127.0.0.1,::1"))

        async def dispatch(scope, receive, send):
            path = scope.get("path", "")
            use_proxy = path != "/admin" and not path.startswith("/admin/")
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
