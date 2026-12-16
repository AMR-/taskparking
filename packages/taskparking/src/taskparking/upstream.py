"""Upstream process/connection manager (daemon side).

Upstream process management:
  1. Prefer HTTP: an HTTP entry means no spawn.
  2. Lazy, shared spawn: a stdio upstream is started only when a park
     references it, one instance per upstream shared by all its parks,
     stopped after the last park ends plus an idle timeout.
  3. Non-interactive signal: spawned upstreams get TASKPARKING_WATCHER=1.
  4. Auth and missing-command failures move the park to blocked_auth and
     notify once. Transient connection failures are retried.
  5. Secrets by reference: ${VAR} in env/headers is expanded from the
     daemon's environment at connection time and never persisted.

FastMCP 4 API used:
  - fastmcp.Client(transport_or_server, mode="auto") negotiates 2026-07-28 so
    Tasks work; older FastMCP had no `mode` kwarg, so we fall back.
  - fastmcp.client.transports.StdioTransport(command, args, env, cwd)
  - fastmcp.client.transports.StreamableHttpTransport(url, headers)
  - Passing a FastMCP server instance gives an in-memory transport (tests).
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import os
import re
import time
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable
from weakref import WeakValueDictionary

from mcp_types import CONNECTION_CLOSED, INVALID_REQUEST

from taskparking.config import UpstreamSpec, expand_env


class UpstreamError(RuntimeError):
    pass


class UpstreamUnknown(UpstreamError):
    pass


class UpstreamAuthError(UpstreamError):
    """Could not start or authenticate to the upstream. Park -> blocked_auth."""


class UpstreamBindingError(UpstreamAuthError):
    """A park's upstream is no longer the one authorized at creation."""


class NotTaskCapable(UpstreamError):
    """The tool isn't task=True or the server lacks the Tasks extension."""


class UpstreamToolError(UpstreamError):
    """The upstream tool ran and returned is_error=True. Permanent for that call; not retried."""


_AUTH_WORDS = re.compile(
    r"\b(401|403|unauthori[sz]ed|forbidden|authentication failed|invalid[_ ]token|"
    r"token expired|not authenticated|login required|needs a human \(auth or prompt\))"
    r"(?=\W|$)"
)


def looks_like_auth_error(exc: BaseException) -> bool:
    name = type(exc).__name__.lower()
    if "auth" in name or "permission" in name or "unauthorized" in name or "forbidden" in name:
        return True
    return bool(_AUTH_WORDS.search(str(exc).lower()))


def normalize_result(res: Any) -> Any:
    """Turn a fastmcp CallToolResult into plain JSON-able Python."""
    if res is None:
        return None
    if getattr(res, "is_error", False):
        texts = [getattr(c, "text", "") for c in getattr(res, "content", []) or []]
        message = "upstream tool error: " + " ".join(t for t in texts if t)
        error = UpstreamToolError(message)
        if looks_like_auth_error(error):
            raise UpstreamAuthError(message)
        raise error
    sc = getattr(res, "structured_content", None)
    if sc is not None:
        # A plain tool payload may also have a single field named "result".
        fastmcp_meta = (getattr(res, "meta", None) or {}).get("fastmcp")
        if (isinstance(fastmcp_meta, dict) and fastmcp_meta.get("wrap_result") is True
                and isinstance(sc, dict) and "result" in sc):
            return sc["result"]
        return sc
    data = getattr(res, "data", None)
    if data is not None:
        return data.model_dump(mode="json") if hasattr(data, "model_dump") else data
    content = getattr(res, "content", None)
    if content:
        texts = [getattr(c, "text", None) for c in content]
        texts = [t for t in texts if t is not None]
        return texts[0] if len(texts) == 1 else texts
    return res


def _make_client(target: Any, **kwargs: Any):
    from fastmcp import Client  # imported lazily so the core imports without fastmcp installed (tests of pure modules)

    from taskparking.events_adapter import client_extensions

    ext = client_extensions()  # MCP Events (event parks), when fastmcp-events is installed
    if ext and "extensions" not in kwargs:
        kwargs["extensions"] = ext

    try:
        return Client(target, mode="auto", **kwargs)
    except TypeError:
        return Client(target, **kwargs)


def build_transport(spec: UpstreamSpec, env: dict[str, str] | None = None) -> Any:
    from fastmcp.client.transports import StdioTransport, StreamableHttpTransport

    env = os.environ if env is None else env
    if spec.is_http:
        headers = expand_env(spec.headers, env)
        return StreamableHttpTransport(spec.url, headers=headers or None)
    if not spec.command:
        raise UpstreamError(f"upstream {spec.name!r} has neither url nor command")
    if spec.spawn == "never":
        raise UpstreamAuthError(f"upstream {spec.name!r} is configured spawn=never and has no HTTP url")
    child_env = dict(env)
    child_env.update(expand_env(spec.env, env))
    child_env["TASKPARKING_WATCHER"] = "1"
    return StdioTransport(command=spec.command, args=list(spec.args), env=child_env, cwd=spec.cwd)


@dataclass
class ToolSubmission:
    task: Any | None = None
    result: Any = None
    client: Any = None


@dataclass
class _Conn:
    route: UpstreamRoute
    client: Any
    last_used: float
    in_flight: int = 0


@dataclass(frozen=True)
class UpstreamRoute:
    name: str
    scope: str
    cwd: str | None
    binding: str
    spec: UpstreamSpec | None = field(repr=False)
    in_memory: bool = False

    @property
    def available(self) -> bool:
        return self.spec is not None or self.in_memory


def project_cwd(cwd: str | None) -> str | None:
    if not cwd:
        return None
    path = Path(cwd)
    if not path.is_absolute():
        raise ValueError("upstream origin cwd must be absolute")
    return os.path.normcase(str(path.resolve()))


def upstream_summary(spec: UpstreamSpec) -> dict[str, Any]:
    # URL paths, arguments, and headers can contain credentials. Do not send them to the model.
    return {"name": spec.name, "kind": "http" if spec.is_http else "stdio", "source": spec.source}


@dataclass
class UpstreamManager:
    resolve: Callable[[str, str | None, str], UpstreamSpec | None]
    idle_seconds: float = 120.0
    active_parks: Callable[[str], int] = lambda binding: 0
    # Tests inject FastMCP server instances here; name -> server (in-memory transport).
    in_memory: dict[str, Any] = field(default_factory=dict)
    _conns: dict[str, _Conn] = field(default_factory=dict)
    _locks: WeakValueDictionary[str, asyncio.Lock] = field(default_factory=WeakValueDictionary)

    def _lock(self, name: str) -> asyncio.Lock:
        return self._locks.setdefault(name, asyncio.Lock())

    def bind(self, name: str, *, cwd: str | None = None, scope: str = "local") -> UpstreamRoute:
        cwd = project_cwd(cwd) if scope == "local" else None
        in_memory = scope == "local" and name in self.in_memory
        spec = None if in_memory else copy.deepcopy(self.resolve(name, cwd, scope))
        # Fingerprint definitions, not expanded credentials: replacing a reference changes
        # the binding; rotating the value of the same reference does not.
        definition = "in_memory" if in_memory else None if spec is None else asdict(spec)
        wire = json.dumps([1, name, scope, cwd, definition], sort_keys=True, separators=(",", ":"))
        binding = "v1:" + hashlib.sha256(wire.encode()).hexdigest()
        return UpstreamRoute(name, scope, cwd, binding, spec, in_memory)

    def describe(self, name: str) -> dict[str, Any] | None:
        route = self.bind(name)
        if route.in_memory:
            return {"name": name, "kind": "in_memory", "source": "in_memory"}
        return upstream_summary(route.spec) if route.spec else None

    async def client(self, target: str | UpstreamRoute) -> Any:
        """Get (lazily opening) the shared client for an upstream."""
        route = self.bind(target) if isinstance(target, str) else target
        name, binding = route.name, route.binding
        async with self._lock(binding):
            conn = self._conns.get(binding)
            if conn is not None:
                conn.last_used = time.time()
                return conn.client
            if route.in_memory:
                client = _make_client(self.in_memory[name])
            else:
                spec = route.spec
                if spec is None:
                    raise UpstreamUnknown(f"unknown upstream {name!r} in the recorded scope")
                try:
                    client = _make_client(build_transport(spec))
                except UpstreamAuthError:
                    raise
                except Exception as e:  # noqa: BLE001
                    raise UpstreamError(f"cannot build transport for {name!r}: {e}") from e
            try:
                await client.__aenter__()
            except Exception as e:  # noqa: BLE001
                message = f"could not connect to upstream {name!r}: {type(e).__name__}: {e}"
                if isinstance(e, FileNotFoundError) or looks_like_auth_error(e):
                    raise UpstreamAuthError(message) from e
                raise UpstreamError(message) from e
            self._conns[binding] = _Conn(route=route, client=client, last_used=time.time())
            return client

    async def close(self, target: str | UpstreamRoute) -> None:
        route = self.bind(target) if isinstance(target, str) else target
        await self._close(route)

    async def _close(self, route: UpstreamRoute, *, expected_client: Any = None,
                     idle_before: float | None = None) -> bool:
        async with self._lock(route.binding):
            conn = self._conns.get(route.binding)
            if conn is None or (expected_client is not None and conn.client is not expected_client):
                return False
            if idle_before is not None and (conn.in_flight or conn.last_used > idle_before
                                            or self.active_parks(route.binding)):
                return False
            self._conns.pop(route.binding)
            try:
                await conn.client.__aexit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass
            return True

    async def close_all(self) -> None:
        for conn in list(self._conns.values()):
            await self.close(conn.route)

    async def reap_idle(self, now: float | None = None) -> list[str]:
        """Close connections with no active parks that have been idle past the timeout."""
        now = time.time() if now is None else now
        closed: list[str] = []
        for binding, conn in list(self._conns.items()):
            if now - conn.last_used >= self.idle_seconds and self.active_parks(binding) == 0:
                if await self._close(conn.route, expected_client=conn.client, idle_before=now - self.idle_seconds):
                    closed.append(conn.route.name)
        return closed

    @asynccontextmanager
    async def operation(self, route: UpstreamRoute):
        """Use a shared client; evict its exact generation after a transport failure, without replay."""
        client = await self.client(route)
        conn = self._conns.get(route.binding)
        if conn is not None and conn.client is client:
            conn.in_flight += 1
        else:
            conn = None
        try:
            yield client
        except Exception as e:
            if self._looks_dead(client, e):
                await self._close(route, expected_client=client)
            raise
        finally:
            if conn is not None:
                conn.in_flight -= 1
                conn.last_used = time.time()

    async def call_tool(self, target: str | UpstreamRoute, tool: str, args: dict[str, Any] | None = None,
                        timeout: float | None = None) -> Any:
        route = self.bind(target) if isinstance(target, str) else target
        try:
            async with self.operation(route) as client:
                res = await client.call_tool_mcp(tool, args or {}, timeout=timeout)
        except UpstreamError:
            raise
        except Exception as e:  # noqa: BLE001
            if looks_like_auth_error(e):
                raise UpstreamAuthError(f"{route.name}.{tool}: {e}") from e
            raise UpstreamError(f"{route.name}.{tool}: {type(e).__name__}: {e}") from e
        return normalize_result(res)

    @staticmethod
    def _looks_dead(client: Any, exc: BaseException) -> bool:
        try:
            if hasattr(client, "is_connected") and not client.is_connected():
                return True
        except Exception:  # noqa: BLE001
            return True
        chain = [exc]
        seen = set()
        while chain:
            error = chain.pop()
            if id(error) in seen:
                continue
            seen.add(id(error))
            if isinstance(error, (ConnectionError, EOFError)):
                return True
            # Protocol refusals are not transport failures, even if they mention a closed task.
            code = getattr(error, "code", None)
            if code == CONNECTION_CLOSED or (code == INVALID_REQUEST and str(error) == "Session terminated"):
                return True
            if code is None:
                s = f"{type(error).__name__} {error}".lower()
                if any(w in s for w in ("closedresource", "brokenresource", "endofstream", "broken pipe",
                                        "connection reset", "disconnected", "not connected",
                                        "session task completed unexpectedly")):
                    return True
            if error.__cause__ is not None:
                chain.append(error.__cause__)
            if isinstance(error, BaseExceptionGroup):
                chain.extend(error.exceptions)
        return False

    async def submit_tool(self, target: str | UpstreamRoute, tool: str, args: dict[str, Any] | None = None) -> ToolSubmission:
        """Send one tools/call, keeping either the inline result or the Tasks handle."""
        from fastmcp_tasks import ToolTask
        from fastmcp_tasks.client_models import ClientCreateTaskResult
        from mcp_types import CallToolResult

        route = self.bind(target) if isinstance(target, str) else target
        name = route.name
        try:
            async with self.operation(route) as client:
                # The SDK helper raises on an inline response after sending tools/call.
                # Keep both response types here so an inline tool is never sent twice.
                raw = await monitor_session(
                    client, client.session.call_tool(name=tool, arguments=args or {}, allow_claimed=True)
                )
        except UpstreamError:
            raise
        except Exception as e:  # noqa: BLE001
            if looks_like_auth_error(e):
                raise UpstreamAuthError(f"{name}.{tool}: {e}") from e
            raise UpstreamError(f"{name}.{tool}: {type(e).__name__}: {e}") from e
        if isinstance(raw, ClientCreateTaskResult):
            return ToolSubmission(task=ToolTask(client, tool, raw), client=client)
        if isinstance(raw, CallToolResult):
            return ToolSubmission(result=normalize_result(raw))
        raise UpstreamError(f"{name}.{tool}: unsupported tools/call result {type(raw).__name__}")


async def monitor_session(client: Any, call: Any) -> Any:
    """Raw extension requests need the same session-failure monitoring as FastMCP's client methods."""
    monitor = getattr(client, "_await_with_session_monitoring", None)
    return await (monitor(call) if monitor is not None else call)
