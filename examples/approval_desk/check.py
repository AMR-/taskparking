"""Run both ticket entry points through the real TaskParking CLI on loopback."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import socket
import sys
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn

from .server import NAME, TOKEN_ENV, create_server, main as server_main
from .store import ApprovalStore

TIMEOUT = 35


async def _fixture_ticket(db_path: Path, item: str) -> str:
    store = ApprovalStore(db_path)
    async with asyncio.timeout(TIMEOUT):
        while True:
            ticket = await store.pending_approval(item)
            if ticket is not None:
                # The checker starts its cancel and continuation tickets only once
                # the first is terminal. Resolve exactly one unmarked fixture.
                if ticket.continuation is not None:
                    raise RuntimeError("refusing to approve a continuation fixture")
                return ticket.id
            await asyncio.sleep(0.05)


@asynccontextmanager
async def _serve(store: ApprovalStore, token: str) -> AsyncIterator[int]:
    mcp, _ = create_server(store, token=token)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(mcp.http_app(stateless_http=True), log_level="warning"))
        serving = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if serving.done():
                        serving.result()
                        raise RuntimeError("Approval Desk exited before startup")
                    await asyncio.sleep(0.02)
            yield port
        finally:
            server.should_exit = True
            await asyncio.wait_for(serving, timeout=5)


async def _check(env: dict[str, str], tool: str, args: dict, expected: dict) -> dict:
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "taskparking", "check-server", NAME, "--start", tool,
        "--args", json.dumps(args), "--timeout", "12", "--json", "--continuation",
        stdout=asyncio.subprocess.PIPE, env=env,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=TIMEOUT)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"{tool}: check-server failed ({proc.returncode}):\n{stdout.decode()}")
    report = json.loads(stdout)
    checks = {check["name"]: check["status"] for check in report["checks"]}
    required = (
        "terminal state is stable", "cancel stops a pending ticket", "cancel is idempotent",
        "start accepts continuation", "start returns continuation verbatim", "check returns continuation verbatim",
    )
    if (not report["passed"] or report["level"] < 2 or report["terminal"].get("result") != expected
            or any(checks.get(name) != "pass" for name in required)):
        raise RuntimeError(f"{tool}: unexpected result or incomplete checks:\n{stdout.decode()}")
    return report


async def run_checks() -> list[dict]:
    with tempfile.TemporaryDirectory(prefix="approval-desk-") as directory:
        root = Path(directory)
        store = ApprovalStore(root / "desk.sqlite")
        await store.initialize()
        token = secrets.token_urlsafe(32)
        item = "fixture-" + secrets.token_hex(8)
        async with _serve(store, token) as port:
            config = root / "config.toml"
            config.write_text(
                f"""\
[discovery]
claude_code = false
codex = false
opencode = false
project_mcp_json = false

[upstreams.{NAME}]
url = "http://127.0.0.1:{port}/mcp"
headers = {{ Authorization = "Bearer ${{{TOKEN_ENV}}}" }}
""",
                encoding="utf-8",
            )
            env = dict(os.environ, TASKPARKING_HOME=str(root), TASKPARKING_CONFIG=str(config), **{TOKEN_ENV: token})
            approver = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "examples.approval_desk.check", "--approve-fixture", str(store.path), item,
                stdout=asyncio.subprocess.DEVNULL,
            )
            try:
                external = await _check(env, "request_approval", {"item": item}, {"approved": True, "item": item})
                if await asyncio.wait_for(approver.wait(), timeout=5) != 0:
                    raise RuntimeError("fixture approver failed")
                if await store.pending_approval(item) is not None:
                    raise RuntimeError("checker left a fixture approval pending")
            finally:
                if approver.returncode is None:
                    approver.kill()
                    await approver.wait()
            managed = await _check(
                env, "start_build_summary", {"items": ["b", "a"], "delay_s": 5}, {"count": 2, "items": ["a", "b"]},
            )
            return [external, managed]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--approve-fixture", nargs=2, metavar=("DB", "ITEM"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.approve_fixture:
        db, item = args.approve_fixture
        ticket_id = asyncio.run(_fixture_ticket(Path(db), item))
        return server_main(["--db", db, "resolve", ticket_id, "approve"])
    print(json.dumps(asyncio.run(run_checks()), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
