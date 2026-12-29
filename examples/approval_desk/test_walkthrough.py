import asyncio
import json
import os
import secrets
import socket
import sys
from contextlib import asynccontextmanager

from fastmcp import Client
from fastmcp_events import EventsClientExtension, poll_events_mcp

from .server import DB_ENV, TOKEN_ENV

SERVER = (sys.executable, "-m", "examples.approval_desk.server")


@asynccontextmanager
async def _serve(env):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    proc = await asyncio.create_subprocess_exec(*SERVER, "serve", "--port", str(port), "--events-webhooks", env=env)
    try:
        async with asyncio.timeout(10):
            while True:
                if proc.returncode is not None:
                    raise RuntimeError(f"Approval Desk exited with status {proc.returncode}")
                try:
                    _, writer = await asyncio.open_connection("127.0.0.1", port)
                except ConnectionRefusedError:
                    await asyncio.sleep(0.05)
                else:
                    writer.close()
                    await writer.wait_closed()
                    break
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except TimeoutError:
                proc.kill()
                await proc.wait()


async def test_resolve_approval_from_command_while_server_is_down(tmp_path):
    token = secrets.token_urlsafe(32)
    env = {**os.environ, TOKEN_ENV: token, DB_ENV: str(tmp_path / "desk.sqlite")}
    continuation = "Publish the release notes if approved."
    async with _serve(env) as url, Client(url, auth=token, extensions=[EventsClientExtension()]) as client:
        started = (await client.call_tool(
            "request_approval", {"item": "Release notes", "continuation": continuation},
        )).data
        args = {"ticket_id": started["ticket_id"]}
        assert started["status"] == "pending" and started["continuation"] == continuation
        pending = await poll_events_mcp(client, "ticket.finished", args)
        assert not pending.events

    operator_env = {key: value for key, value in env.items() if key != TOKEN_ENV}
    operator = await asyncio.create_subprocess_exec(
        *SERVER, "resolve", started["ticket_id"], "approve", env=operator_env, stdout=asyncio.subprocess.PIPE,
    )
    try:
        output, _ = await asyncio.wait_for(operator.communicate(), timeout=10)
    finally:
        if operator.returncode is None:
            operator.kill()
            await operator.wait()
    assert operator.returncode == 0
    expected = json.loads(output)
    assert expected["status"] == "done"
    assert expected["result"] == {"approved": True, "item": "Release notes"}
    assert expected["continuation"] == continuation

    async with _serve(env) as url, Client(url, auth=token, extensions=[EventsClientExtension()]) as client:
        assert (await client.call_tool("check_ticket", args)).data == expected
        finished = await poll_events_mcp(client, "ticket.finished", args, cursor=pending.cursor)
        assert len(finished.events) == 1 and finished.events[0].data == expected
