"""Front <-> daemon IPC: newline-delimited JSON over a unix socket
(TCP on 127.0.0.1 where unix sockets aren't available).

Request:  {"id": 1, "method": "park", "params": {...}}
Response: {"id": 1, "result": {...}}  |  {"id": 1, "error": {"message": "..."}}

Frames can be large (upstream results, webhook bodies, long notes), so the
stream limit is raised well above asyncio's 64 KiB default on both ends.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Awaitable, Callable

Handler = Callable[[str, dict[str, Any]], Awaitable[Any]]

USE_UNIX = sys.platform != "win32"
LINE_LIMIT = 64 * 1024 * 1024  # 64 MiB per frame


class IpcError(RuntimeError):
    pass


class DaemonUnavailable(IpcError):
    pass


async def _serve_conn(server: "IpcServer", reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    server._writers.add(writer)
    try:
        while True:
            try:
                line = await reader.readline()
            except (ValueError, asyncio.LimitOverrunError):
                # frame over LINE_LIMIT: tell the client, then drop the (now desynced) connection
                writer.write((json.dumps({"id": None, "error": {"message": f"request larger than {LINE_LIMIT} bytes"}}) + "\n").encode())
                await writer.drain()
                break
            if not line:
                break
            req_id = None
            try:
                req = json.loads(line)
                req_id = req.get("id")
                result = await server.handler(req["method"], req.get("params") or {})
                resp = {"id": req_id, "result": result}
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 — surface everything to the caller
                resp = {"id": req_id, "error": {"message": f"{type(e).__name__}: {e}"}}
            writer.write((json.dumps(resp, default=str) + "\n").encode())
            await writer.drain()
    except (ConnectionError, asyncio.IncompleteReadError):
        pass
    finally:
        server._writers.discard(writer)
        writer.close()


def _socket_in_use(path: Path) -> bool:
    """True if something is accepting on this unix socket (so we must not unlink it)."""
    import socket

    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(0.5)
    try:
        s.connect(str(path))
        return True
    except OSError:
        return False
    finally:
        s.close()


class IpcServer:
    def __init__(self, handler: Handler, socket_path: Path, port_file: Path):
        self.handler = handler
        self.socket_path = socket_path
        self.port_file = port_file
        self._server: asyncio.AbstractServer | None = None
        self._writers: set[asyncio.StreamWriter] = set()

    async def start(self) -> None:
        cb = lambda r, w: _serve_conn(self, r, w)  # noqa: E731
        if USE_UNIX:
            self.socket_path.parent.mkdir(parents=True, exist_ok=True)
            if self.socket_path.exists():
                if _socket_in_use(self.socket_path):
                    raise RuntimeError(f"another daemon is listening on {self.socket_path}")
                self.socket_path.unlink()
            self._server = await asyncio.start_unix_server(cb, path=str(self.socket_path), limit=LINE_LIMIT)
            self.socket_path.chmod(0o600)
        else:
            self._server = await asyncio.start_server(cb, host="127.0.0.1", port=0, limit=LINE_LIMIT)
            port = self._server.sockets[0].getsockname()[1]
            self.port_file.parent.mkdir(parents=True, exist_ok=True)
            self.port_file.write_text(str(port))

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            # Unlink first so new fronts fail fast instead of connecting to a closing server.
            if USE_UNIX and self.socket_path.exists():
                self.socket_path.unlink()
            # Accepted connections are not closed by Server.close(); fronts sit in readline()
            # for their whole session, and Python >= 3.12 wait_closed() waits for them.
            for w in list(self._writers):
                w.close()
            try:
                await asyncio.wait_for(self._server.wait_closed(), timeout=2)
            except asyncio.TimeoutError:
                pass
            self._server = None
        if not USE_UNIX and self.port_file.exists():
            self.port_file.unlink()


class IpcClient:
    def __init__(self, socket_path: Path, port_file: Path):
        self.socket_path = socket_path
        self.port_file = port_file
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._id = 0
        self._lock = asyncio.Lock()

    async def connect(self) -> None:
        try:
            if USE_UNIX:
                self._reader, self._writer = await asyncio.open_unix_connection(str(self.socket_path), limit=LINE_LIMIT)
            else:
                port = int(self.port_file.read_text().strip())
                self._reader, self._writer = await asyncio.open_connection("127.0.0.1", port, limit=LINE_LIMIT)
        except (OSError, ValueError) as e:
            raise DaemonUnavailable(str(e)) from e

    async def close(self) -> None:
        if self._writer:
            self._writer.close()
            self._writer = None
            self._reader = None

    async def call(self, method: str, **params: Any) -> Any:
        async with self._lock:
            if self._writer is None:
                await self.connect()
            assert self._reader and self._writer
            self._id += 1
            self._writer.write((json.dumps({"id": self._id, "method": method, "params": params}, default=str) + "\n").encode())
            try:
                await self._writer.drain()
                line = await self._reader.readline()
            except (ConnectionError, OSError) as e:
                await self.close()
                raise DaemonUnavailable(str(e)) from e
            except (ValueError, asyncio.LimitOverrunError) as e:
                await self.close()  # stream is desynced after an over-limit frame
                raise IpcError(f"response larger than {LINE_LIMIT} bytes: {e}") from e
            if not line:
                await self.close()
                raise DaemonUnavailable("daemon closed the connection")
            try:
                resp = json.loads(line)
            except json.JSONDecodeError as e:
                await self.close()
                raise IpcError(f"malformed response from daemon: {e}") from e
            if "error" in resp:
                raise IpcError(resp["error"]["message"])
            return resp.get("result")
