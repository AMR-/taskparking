import asyncio
import secrets
import sys

import pytest

from taskparking import ipc


@pytest.fixture
def tcp_ipc(monkeypatch):
    monkeypatch.setattr(ipc, "USE_UNIX", False)
    if sys.platform != "win32":
        # Exercise the real loopback transport on Unix; Windows runs the same
        # tests with its actual current-user DPAPI implementation.
        sealed = {}

        def dpapi(data, *, protect):
            if protect:
                token = secrets.token_bytes(32)
                sealed[token] = data
                return token
            if data not in sealed:
                raise OSError("credential not available for this user")
            return sealed[data]

        monkeypatch.setattr(ipc, "_dpapi", dpapi)


async def test_tcp_ipc_rejects_unauthenticated_connections(cfg, monkeypatch, tcp_ipc):
    calls = []

    async def handle(method, params):
        calls.append((method, params))
        return "ok"

    server = ipc.IpcServer(handle, cfg.socket_path, cfg.port_file)
    client = ipc.IpcClient(cfg.socket_path, cfg.port_file)
    await server.start()
    try:
        port, key = ipc._read_endpoint(cfg.port_file)
        assert key not in cfg.port_file.read_bytes()
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(b'{"id":1,"method":"ping","params":{}}\n')
            await writer.drain()
            assert await asyncio.wait_for(reader.read(), timeout=3) == b""
        finally:
            writer.close()
            await writer.wait_closed()

        with monkeypatch.context() as no_valid_key:
            no_valid_key.setattr(ipc, "_read_endpoint", lambda _: (port, b"\x00" * len(key)))
            with pytest.raises(ipc.DaemonUnavailable, match="authentication failed"):
                await client.connect()
        assert calls == []

        assert await client.call("ping", check=True) == "ok"
        assert await client.call("ping") == "ok"
        assert calls == [("ping", {"check": True}), ("ping", {})]
    finally:
        await client.close()
        await server.stop()
    assert not cfg.port_file.exists()


async def test_tcp_ipc_rotates_credentials_and_discards_interrupted_stream(cfg, monkeypatch, tcp_ipc):
    started = asyncio.Event()
    release = asyncio.Event()

    async def handle(method, params):
        if method == "wait":
            started.set()
            await release.wait()
        return method

    server = ipc.IpcServer(handle, cfg.socket_path, cfg.port_file)
    client = ipc.IpcClient(cfg.socket_path, cfg.port_file)
    await server.start()
    try:
        _, old_key = ipc._read_endpoint(cfg.port_file)
        await server.stop()
        await server.start()
        port, new_key = ipc._read_endpoint(cfg.port_file)
        assert old_key != new_key

        with monkeypatch.context() as stale:
            stale.setattr(ipc, "_read_endpoint", lambda _: (port, old_key))
            with pytest.raises(ipc.DaemonUnavailable, match="authentication failed"):
                await client.connect()

        waiting = asyncio.create_task(client.call("wait"))
        try:
            await asyncio.wait_for(started.wait(), timeout=3)
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
            assert await asyncio.wait_for(client.call("ping"), timeout=3) == "ping"
        finally:
            release.set()
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
    finally:
        await client.close()
        await server.stop()


async def test_tcp_ipc_fails_closed_when_endpoint_cannot_be_published(cfg, monkeypatch, tcp_ipc):
    async def handle(method, params):
        pytest.fail("unavailable server must not dispatch")

    cfg.port_file.parent.mkdir()
    cfg.port_file.write_text("1234")

    def unavailable(*args, **kwargs):
        raise OSError("credential protection unavailable")

    monkeypatch.setattr(ipc, "_dpapi", unavailable)
    server = ipc.IpcServer(handle, cfg.socket_path, cfg.port_file)
    with pytest.raises(OSError, match="credential protection unavailable"):
        await server.start()
    assert server._server is None
    with pytest.raises(ipc.DaemonUnavailable, match="restart"):
        await ipc.IpcClient(cfg.socket_path, cfg.port_file).connect()
