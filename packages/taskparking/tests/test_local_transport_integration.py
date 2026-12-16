"""Real local MCP front, daemon IPC, and FastMCP upstream transports."""

import asyncio
import json
import os
import socket
import sys
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import pytest
import uvicorn
from fastmcp import Client, Context, FastMCP
from fastmcp.client.transports import StdioTransport
from fastmcp.utilities.tasks import TaskConfig
from fastmcp_tasks import TasksExtension
from fastmcp_tasks.client_models import (
    ClientGetTaskResult,
    GetTaskRequest,
    GetTaskRequestParams,
)
from mcp_types import ElicitRequest, ElicitRequestFormParams, InputRequiredResult

from taskparking.config import load_config
from taskparking.daemon import connect
from taskparking.ipc import DaemonUnavailable


@pytest.fixture
def local_config(tmp_path, monkeypatch):
    # Unix socket paths have a small system limit; pytest's base path can be long.
    with TemporaryDirectory(prefix="tp-e2e-") as home:
        config = Path(home) / "config.toml"
        for key, value in {
            "TASKPARKING_HOME": home,
            "TASKPARKING_CONFIG": str(config),
            "HOME": home,
            "USERPROFILE": home,
            "XDG_CONFIG_HOME": home,
            "NO_PROXY": "127.0.0.1",
            "no_proxy": "127.0.0.1",
            "FASTMCP_SHOW_SERVER_BANNER": "false",
        }.items():
            monkeypatch.setenv(key, value)
        monkeypatch.delenv("TASKPARKING_CLOCK", raising=False)
        monkeypatch.chdir(tmp_path)

        def write(upstream):
            config.write_text(
                """
[daemon]
auto_start = false
tick_seconds = 0.05

[discovery]
claude_code = false
codex = false
opencode = false
project_mcp_json = false

[notify]
default = []

[upstreams.work]
"""
                + upstream,
                encoding="utf-8",
            )
            return load_config(config)

        yield write


@asynccontextmanager
async def connected_ipc(cfg):
    client = await connect(cfg, auto_start=False)
    try:
        yield client
    finally:
        await client.close()


@asynccontextmanager
async def daemon_process(cfg):
    with cfg.log_path.open("wb") as log:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "taskparking",
            "daemon",
            stdout=log,
            stderr=log,
        )
        try:
            async with asyncio.timeout(15):
                while True:
                    if proc.returncode is not None:
                        pytest.fail(cfg.log_path.read_text(encoding="utf-8"))
                    try:
                        async with connected_ipc(cfg) as ipc:
                            assert (await ipc.call("ping"))["pid"] == proc.pid
                        break
                    except DaemonUnavailable:
                        await asyncio.sleep(0.05)
            yield proc.pid
            async with asyncio.timeout(15):
                async with connected_ipc(cfg) as ipc:
                    assert await ipc.call("shutdown") == {"stopping": True}
                assert await proc.wait() == 0, cfg.log_path.read_text(encoding="utf-8")
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()


def front_client():
    return Client(
        StdioTransport(
            command=sys.executable,
            args=["-m", "taskparking", "serve"],
            env=dict(os.environ),
            cwd=os.getcwd(),
        ),
        timeout=15,
    )


async def call(client, name, **args):
    return (await client.call_tool(name, args)).structured_content


async def test_front_calls_stdio_upstream_once(local_config, tmp_path):
    calls = tmp_path / "upstream calls.txt"
    script = """
import sys
from pathlib import Path
from fastmcp import FastMCP

mcp = FastMCP("inline")

@mcp.tool
def record(message: str) -> dict:
    with Path(sys.argv[1]).open("a", encoding="utf-8") as output:
        output.write(message + "\\n")
    return {"received": message}

mcp.run(transport="stdio")
"""
    cfg = local_config(
        f"command = {json.dumps(sys.executable)}\n"
        f"args = {json.dumps(['-c', script, str(calls)])}\n"
    )
    async with daemon_process(cfg), front_client() as front:
        result = await call(
            front, "call", server="work", tool="record", args={"message": "one call"}
        )
        assert result == {"parked": False, "result": {"received": "one call"}}
        assert calls.read_text(encoding="utf-8").splitlines() == ["one call"]


@asynccontextmanager
async def http_upstream(mcp):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(
            uvicorn.Config(
                mcp.http_app(),
                log_level="warning",
                timeout_graceful_shutdown=5,
            )
        )
        serving = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(15):
                while not server.started:
                    if serving.done():
                        await serving
                        pytest.fail("HTTP upstream exited before listening")
                    await asyncio.sleep(0.05)
            yield f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
        finally:
            server.should_exit = True
            await asyncio.wait_for(serving, timeout=15)


async def test_front_recovers_http_tasks_across_daemon_restart(local_config, handoff):
    mcp = FastMCP("restart-upstream")
    mcp.add_extension(TasksExtension(url="memory://", name=f"restart-{uuid4()}"))
    issue_question = asyncio.Event()
    waiting_to_cancel = asyncio.Event()
    finish_unfinished = asyncio.Event()
    legs = []
    task_config = TaskConfig(mode="required", poll_interval=timedelta(milliseconds=100))

    @mcp.tool(task=task_config)
    async def approval(ctx: Context) -> dict | InputRequiredResult:
        if ctx.input_responses is None:
            legs.append("question")
            await issue_question.wait()
            return InputRequiredResult(
                result_type="input_required",
                input_requests={
                    "approval": ElicitRequest(
                        params=ElicitRequestFormParams(
                            message="Approve this run?",
                            requested_schema={
                                "type": "object",
                                "properties": {"proceed": {"type": "boolean"}},
                                "required": ["proceed"],
                            },
                        )
                    )
                },
            )
        legs.append("answer")
        return {"approved": ctx.input_responses["approval"].content["proceed"]}

    @mcp.tool(task=task_config)
    async def unfinished() -> None:
        waiting_to_cancel.set()
        await finish_unfinished.wait()

    async with http_upstream(mcp) as url, AsyncExitStack() as cleanup:
        # Release blocked tools even if an assertion fails, so the upstream can shut down.
        cleanup.callback(issue_question.set)
        cleanup.callback(finish_unfinished.set)
        cfg = local_config(f"url = {json.dumps(url)}\n")
        async with front_client() as front:
            async with daemon_process(cfg) as before_pid:
                ids = {}
                for tool in ("approval", "unfinished"):
                    started = await call(
                        front, "call", server="work", tool=tool, inline_wait_s=0
                    )
                    assert started["parked"] is False
                    wait_on = started["wait_on"]
                    assert wait_on["kind"] == "task"
                    assert wait_on["task_id"]
                    # Attach to the already-running task instead of calling it again.
                    parked = await call(
                        front,
                        "park",
                        handoff=handoff,
                        wait_on={**wait_on, "poll_interval_s": 1},
                    )
                    ids[tool] = (parked["parked_id"], wait_on["task_id"])
                await asyncio.wait_for(waiting_to_cancel.wait(), timeout=10)

            async with daemon_process(cfg) as after_pid:
                assert before_pid != after_pid
                approval_id, _ = ids["approval"]
                cancel_id, cancel_task_id = ids["unfinished"]
                assert (await call(front, "resume", parked_id=approval_id))[
                    "status"
                ] == "waiting"
                issue_question.set()
                question = await call(
                    front, "wait", parked_id=approval_id, max_seconds=10
                )
                assert question["status"] == "input_required", question
                [(request_key, request)] = question["result"]["input_requests"].items()
                assert request["method"] == "elicitation/create"
                assert request["params"]["message"] == "Approve this run?"
                answered = await call(
                    front,
                    "answer",
                    parked_id=approval_id,
                    responses={request_key: {"proceed": True}},
                )
                assert answered["status"] == "waiting"
                done = await call(front, "wait", parked_id=approval_id, max_seconds=10)
                assert done["status"] == "done", done
                assert done["result"] == {"approved": True}
                assert done["handoff"] == handoff
                assert legs == ["question", "answer"]

                cancelled = await call(front, "cancel_parked", parked_id=cancel_id)
                assert cancelled["status"] == "cancelled"
                # Local cancellation is best effort; confirm the real upstream saw it.
                async with Client(url, timeout=10) as upstream:
                    task = await upstream.session.send_request(
                        GetTaskRequest(
                            params=GetTaskRequestParams(task_id=cancel_task_id)
                        ),
                        ClientGetTaskResult,
                    )
                assert task.task_id == cancel_task_id and task.status == "cancelled"
