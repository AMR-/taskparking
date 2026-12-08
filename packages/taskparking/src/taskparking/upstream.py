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

FastMCP 4 API notes (verify on first run):
  - fastmcp.Client(transport_or_server, mode="auto") negotiates 2026-07-28 so
    Tasks work; older FastMCP had no `mode` kwarg, so we fall back.
  - fastmcp.client.transports.StdioTransport(command, args, env, cwd)
  - fastmcp.client.transports.StreamableHttpTransport(url, headers)
  - Passing a FastMCP server instance gives an in-memory transport (tests).
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from taskparking.config import UpstreamSpec, expand_env


class UpstreamError(RuntimeError):
    pass


class UpstreamUnknown(UpstreamError):
    pass


class UpstreamAuthError(UpstreamError):
    """Could not start or authenticate to the upstream. Park -> blocked_auth."""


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
    data = getattr(res, "data", None)
    if data is not None:
        return data
    sc = getattr(res, "structured_content", None)
    if sc:
        # FastMCP wraps bare returns as {"result": ...}
        if isinstance(sc, dict) and set(sc) == {"result"}:
            return sc["result"]
        return sc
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
class _Conn:
    client: Any
    last_used: float
    opened_at: float
    refs: int = 0


@dataclass
class UpstreamManager:
    resolve: Callable[[str], UpstreamSpec | None]
    idle_seconds: float = 120.0
    active_parks: Callable[[str], int] = lambda name: 0
    # Tests inject FastMCP server instances here; name -> server (in-memory transport).
    in_memory: dict[str, Any] = field(default_factory=dict)
    _conns: dict[str, _Conn] = field(default_factory=dict)
    _locks: dict[str, asyncio.Lock] = field(default_factory=dict)

    def _lock(self, name: str) -> asyncio.Lock:
        return self._locks.setdefault(name, asyncio.Lock())

    def describe(self, name: str) -> dict[str, Any] | None:
        if name in self.in_memory:
            return {"name": name, "kind": "in_memory", "source": "in_memory"}
        spec = self.resolve(name)
        return spec.redacted() if spec else None

    async def client(self, name: str) -> Any:
        """Get (lazily opening) the shared client for an upstream."""
        async with self._lock(name):
            conn = self._conns.get(name)
            if conn is not None:
                conn.last_used = time.time()
                return conn.client
            if name in self.in_memory:
                client = _make_client(self.in_memory[name])
            else:
                spec = self.resolve(name)
                if spec is None:
                    raise UpstreamUnknown(
                        f"unknown upstream {name!r}: not in TaskParking config and not found in any host MCP config"
                    )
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
            now = time.time()
            self._conns[name] = _Conn(client=client, last_used=now, opened_at=now)
            return client

    async def close(self, name: str) -> None:
        async with self._lock(name):
            conn = self._conns.pop(name, None)
        if conn is not None:
            try:
                await conn.client.__aexit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass

    async def close_all(self) -> None:
        for name in list(self._conns):
            await self.close(name)

    async def reap_idle(self, now: float | None = None) -> list[str]:
        """Close connections with no active parks that have been idle past the timeout."""
        now = time.time() if now is None else now
        closed: list[str] = []
        for name, conn in list(self._conns.items()):
            if self.active_parks(name) == 0 and now - conn.last_used >= self.idle_seconds:
                await self.close(name)
                closed.append(name)
        return closed

    async def call_tool(self, name: str, tool: str, args: dict[str, Any] | None = None, timeout: float | None = None) -> Any:
        client = await self.client(name)
        try:
            kwargs: dict[str, Any] = {}
            if timeout is not None:
                kwargs["timeout"] = timeout
            res = await client.call_tool(tool, args or {}, **kwargs)
        except Exception as e:  # noqa: BLE001
            if looks_like_auth_error(e):
                raise UpstreamAuthError(f"{name}.{tool}: {e}") from e
            if self._looks_dead(client, e):
                await self.close(name)  # next call reconnects / respawns instead of failing forever
            raise UpstreamError(f"{name}.{tool}: {type(e).__name__}: {e}") from e
        return normalize_result(res)

    @staticmethod
    def _looks_dead(client: Any, exc: BaseException) -> bool:
        try:
            if hasattr(client, "is_connected") and not client.is_connected():
                return True
        except Exception:  # noqa: BLE001
            return True
        s = f"{type(exc).__name__} {exc}".lower()
        return any(w in s for w in ("closed", "broken pipe", "connection reset", "disconnected", "eof", "not connected"))

    async def call_tool_task(self, name: str, tool: str, args: dict[str, Any] | None = None) -> Any:
        """Start an MCP task on the upstream; returns a fastmcp_tasks ToolTask handle."""
        client = await self.client(name)
        try:
            from fastmcp_tasks import call_tool_task  # noqa: WPS433
        except ImportError as e:
            raise NotTaskCapable("fastmcp-tasks is not installed in the daemon environment") from e
        try:
            return await call_tool_task(client, tool, args or {})
        except Exception as e:  # noqa: BLE001
            msg = f"{type(e).__name__}: {e}".lower()
            if looks_like_auth_error(e):
                raise UpstreamAuthError(f"{name}.{tool}: {e}") from e
            if "task" in msg and ("not" in msg or "support" in msg or "capab" in msg or "extension" in msg):
                raise NotTaskCapable(f"{name}.{tool}: {e}") from e
            raise UpstreamError(f"{name}.{tool}: {type(e).__name__}: {e}") from e
