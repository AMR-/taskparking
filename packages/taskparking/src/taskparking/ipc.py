"""Front <-> daemon IPC: newline-delimited JSON over a Unix socket or, on
Windows, loopback TCP with mutual authentication before the first JSON frame.

Request:  {"id": 1, "method": "park", "params": {...}}
Response: {"id": 1, "result": {...}}  |  {"id": 1, "error": {"message": "..."}}

Frames can be large (upstream results, webhook bodies, long notes), so the
stream limit is raised well above asyncio's 64 KiB default on both ends.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import secrets
import struct
import sys
import tempfile
from pathlib import Path
from typing import Any, Awaitable, Callable

Handler = Callable[[str, dict[str, Any]], Awaitable[Any]]

USE_UNIX = sys.platform != "win32"
LINE_LIMIT = 64 * 1024 * 1024  # 64 MiB per frame
_AUTH_VERSION = b"TaskParking-IPC-v1\0"
_AUTH_SIZE = 32  # key, nonce and SHA-256 MAC size
_AUTH_TIMEOUT = 2
_ENDPOINT_LIMIT = 16 * 1024


class IpcError(RuntimeError):
    pass


class DaemonUnavailable(IpcError):
    pass


def _dpapi(data: bytes, *, protect: bool) -> bytes:
    """Protect the endpoint for the current Windows user, never for the machine."""
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    operation = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    operation.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p,
                          ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    operation.restype = wintypes.BOOL
    free = ctypes.WinDLL("kernel32").LocalFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_void_p
    buf = ctypes.create_string_buffer(data, len(data))
    blob = Blob(len(data), ctypes.addressof(buf))
    out = Blob()
    try:
        # CRYPTPROTECT_UI_FORBIDDEN; do not set CRYPTPROTECT_LOCAL_MACHINE.
        if not operation(ctypes.byref(blob), None, None, None, None, 1, ctypes.byref(out)):
            raise ctypes.WinError(ctypes.get_last_error())
        return ctypes.string_at(out.data, out.size)
    finally:
        ctypes.memset(blob.data, 0, blob.size)
        if out.data:
            ctypes.memset(out.data, 0, out.size)
            free(out.data)


async def _publish_endpoint(path: Path, port: int, key: bytes) -> bytes:
    encoded = _AUTH_VERSION + _dpapi(struct.pack("!H", port) + key, protect=True)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
        for attempt in range(5):
            try:
                os.replace(temp, path)
                break
            except PermissionError as exc:
                # Windows can refuse replacement while a front has the old
                # descriptor briefly open. Retry with no partial publication.
                if getattr(exc, "winerror", None) not in (5, 32) or attempt == 4:
                    raise
                await asyncio.sleep(0.05)
    finally:
        Path(temp).unlink(missing_ok=True)
    return encoded


def _read_endpoint(path: Path) -> tuple[int, bytes]:
    with path.open("rb") as stream:
        encoded = stream.read(_ENDPOINT_LIMIT + 1)
    if not len(_AUTH_VERSION) < len(encoded) <= _ENDPOINT_LIMIT or not encoded.startswith(_AUTH_VERSION):
        raise ValueError("invalid TCP IPC endpoint; restart the TaskParking daemon")
    data = _dpapi(encoded[len(_AUTH_VERSION):], protect=False)
    if len(data) != 2 + _AUTH_SIZE:
        raise ValueError("invalid TCP IPC endpoint")
    port = struct.unpack("!H", data[:2])[0]
    if not port:
        raise ValueError("invalid TCP IPC port")
    return port, data[2:]


async def _authenticate(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                        key: bytes, *, server: bool) -> None:
    local = writer.get_extra_info("sockname")[1]
    peer = writer.get_extra_info("peername")[1]
    channel = struct.pack("!HH", peer, local) if server else struct.pack("!HH", local, peer)

    def proof(role: bytes, client_nonce: bytes, server_nonce: bytes) -> bytes:
        # Both endpoints are fixed at 127.0.0.1. Bind to the TCP port pair
        # so a proof from a different connection won't verify.
        return hmac.digest(key, _AUTH_VERSION + role + channel + client_nonce + server_nonce, "sha256")

    async with asyncio.timeout(_AUTH_TIMEOUT):
        nonce = secrets.token_bytes(_AUTH_SIZE)
        if server:
            client_nonce = await reader.readexactly(len(_AUTH_VERSION) + _AUTH_SIZE)
            if not client_nonce.startswith(_AUTH_VERSION):
                raise ValueError("invalid TCP IPC handshake")
            client_nonce = client_nonce[len(_AUTH_VERSION):]
            writer.write(nonce + proof(b"server", client_nonce, nonce))
            await writer.drain()
            got = await reader.readexactly(_AUTH_SIZE)
            want = proof(b"client", client_nonce, nonce)
        else:
            writer.write(_AUTH_VERSION + nonce)
            await writer.drain()
            answer = await reader.readexactly(2 * _AUTH_SIZE)
            server_nonce, got = answer[:_AUTH_SIZE], answer[_AUTH_SIZE:]
            want = proof(b"server", nonce, server_nonce)
        if not hmac.compare_digest(got, want):
            raise ValueError("TCP IPC authentication failed")
        if not server:
            writer.write(proof(b"client", nonce, server_nonce))
            await writer.drain()


async def _serve_conn(server: "IpcServer", reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                      key: bytes | None = None) -> None:
    server._writers.add(writer)
    try:
        if key is not None:
            try:
                await _authenticate(reader, writer, key, server=True)
            except (TimeoutError, ValueError):
                return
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
        self._endpoint: bytes | None = None

    async def start(self) -> None:
        key = None
        if USE_UNIX:
            self.socket_path.parent.mkdir(parents=True, exist_ok=True)
            if self.socket_path.exists():
                if _socket_in_use(self.socket_path):
                    raise RuntimeError(f"another daemon is listening on {self.socket_path}")
                self.socket_path.unlink()
            server = await asyncio.start_unix_server(
                lambda r, w: _serve_conn(self, r, w), path=str(self.socket_path),
                limit=LINE_LIMIT, start_serving=False,
            )
        else:
            key = secrets.token_bytes(_AUTH_SIZE)
            server = await asyncio.start_server(
                lambda r, w: _serve_conn(self, r, w, key), host="127.0.0.1", port=0,
                limit=LINE_LIMIT, start_serving=False,
            )
        self._server = server
        try:
            if key is None:
                self.socket_path.chmod(0o600)
            await server.start_serving()
            if key is not None:
                port = server.sockets[0].getsockname()[1]
                self._endpoint = await _publish_endpoint(self.port_file, port, key)
        except BaseException:
            await self.stop()
            raise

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
        if self._endpoint is not None:
            try:
                with self.port_file.open("rb") as stream:
                    same = stream.read(_ENDPOINT_LIMIT + 1) == self._endpoint
                if same:
                    self.port_file.unlink(missing_ok=True)
            except OSError:
                # A stale endpoint won't authenticate and is replaced on startup.
                pass
            self._endpoint = None


class IpcClient:
    def __init__(self, socket_path: Path, port_file: Path):
        self.socket_path = socket_path
        self.port_file = port_file
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._id = 0
        self._lock = asyncio.Lock()

    async def connect(self) -> None:
        writer = None
        try:
            if USE_UNIX:
                reader, writer = await asyncio.open_unix_connection(str(self.socket_path), limit=LINE_LIMIT)
            else:
                port, key = _read_endpoint(self.port_file)
                reader, writer = await asyncio.open_connection("127.0.0.1", port, limit=LINE_LIMIT)
                await _authenticate(reader, writer, key, server=False)
            self._reader, self._writer = reader, writer
        except (OSError, ValueError, asyncio.IncompleteReadError) as e:
            raise DaemonUnavailable(str(e)) from e
        finally:
            if writer is not None and writer is not self._writer:
                writer.close()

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
            request_id = self._id
            frame = json.dumps({"id": request_id, "method": method, "params": params}, default=str) + "\n"
            try:
                self._writer.write(frame.encode())
                await self._writer.drain()
                line = await self._reader.readline()
            except asyncio.CancelledError:
                await self.close()
                raise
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
            except (UnicodeDecodeError, json.JSONDecodeError) as e:
                await self.close()
                raise IpcError(f"malformed response from daemon: {e}") from e
            if not isinstance(resp, dict) or type(resp.get("id")) is not int or resp["id"] != request_id:
                await self.close()
                raise IpcError(f"mismatched response ID from daemon (expected {request_id})")
            if "error" in resp:
                raise IpcError(resp["error"]["message"])
            return resp.get("result")
