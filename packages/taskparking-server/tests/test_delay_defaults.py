import asyncio
import base64
import hashlib
import hmac
import json
import runpy
import sqlite3
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp_tasks import call_tool_task

from taskparking_server import STRICT, CallbackRejected
from taskparking_server.callbacks import check_callback

DEMO = Path(__file__).resolve().parents[3] / "examples" / "delay_server" / "server.py"


def _load_demo(tmp_path, monkeypatch, callback_policy=None):
    monkeypatch.setenv("DELAY_DB", str(tmp_path / "demo.sqlite"))
    monkeypatch.setenv("MAX_PENDING", "1")
    for var in ("HOST", "DELAY_CALLBACKS", "DELAY_PUBLIC"):
        monkeypatch.delenv(var, raising=False)
    if callback_policy is not None:
        monkeypatch.setenv("DELAY_CALLBACKS", callback_policy)
    return runpy.run_path(str(DEMO))


@pytest.fixture
def demo(tmp_path, monkeypatch):
    return _load_demo(tmp_path, monkeypatch)


def test_delay_server_defaults_and_public_gate(demo, monkeypatch):
    host = demo["_http_host"]
    mcp, parkable = demo["mcp"], demo["parkable"]
    assert host(mcp, parkable) == "127.0.0.1"
    assert demo["CALLBACKS"] is STRICT
    with pytest.raises(CallbackRejected, match="https"):
        check_callback("http://127.0.0.1:8080/receipt", None, demo["CALLBACKS"])

    monkeypatch.setenv("HOST", "0.0.0.0")
    with pytest.raises(ValueError, match="DELAY_PUBLIC"):
        host(mcp, parkable)
    monkeypatch.setenv("DELAY_PUBLIC", "1")
    with pytest.raises(ValueError, match="authentication and ticket ownership"):
        host(mcp, parkable)


def test_delay_server_refuses_invalid_egress_policy(tmp_path, monkeypatch):
    monkeypatch.setenv("DELAY_DB", str(tmp_path / "do-not-create.sqlite"))
    monkeypatch.setenv("DELAY_CALLBACKS", "strcit")
    with pytest.raises(ValueError, match="DELAY_CALLBACKS"):
        runpy.run_path(str(DEMO))
    assert not (tmp_path / "do-not-create.sqlite").exists()


async def test_delay_server_ticket_limit_admits_first_and_releases_cancelled_slot(demo):
    async with Client(demo["mcp"]) as client:
        tools = {tool.name: tool.input_schema["properties"] for tool in await client.list_tools()}
        for name in ("delay", "delay_until"):
            assert {"callback_url", "callback_secret"}.isdisjoint(tools[name])
            assert {"callback_url", "callback_secret"} <= tools[f"start_{name}"].keys()
        first = (await client.call_tool("start_delay", {"seconds": 20})).data
        assert first["status"] == "pending"
        rejected = await client.call_tool("start_delay", {"seconds": 20}, raise_on_error=False)
        assert rejected.is_error and "at most 1 pending tickets" in rejected.content[0].text
        assert (await client.call_tool("delay", {"seconds": 0})).data["payload"] is None
        task = await call_tool_task(client, "delay", {"seconds": 0, "payload": "task"})
        assert task.task_id
        assert (await task.result()).data["payload"] == "task"
        assert (await client.call_tool("cancel_ticket", {"ticket_id": first["ticket_id"]})).data["cancelled"]
        second = (await client.call_tool("start_delay", {"seconds": 20})).data
        assert second["status"] == "pending" and second["ticket_id"] != first["ticket_id"]
        assert (await client.call_tool("cancel_ticket", {"ticket_id": second["ticket_id"]})).data["cancelled"]


@pytest.mark.parametrize(("path", "status"), [
    ("delay", "done"), ("delay_until", "failed"), ("cancel", "failed"), ("legacy", "done"),
])
async def test_delay_callback_observes_committed_terminal_ticket(tmp_path, monkeypatch, path, status):
    demo = _load_demo(tmp_path, monkeypatch, callback_policy="local")
    db = tmp_path / "demo.sqlite"
    key = bytes(range(32))
    secret = "whsec_" + base64.b64encode(key).decode()
    received = []
    posted = threading.Event()

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            body = self.rfile.read(int(self.headers["Content-Length"]))
            event = json.loads(body)
            # A separate SQLite connection can only observe committed state.
            with closing(sqlite3.connect(db)) as conn:
                row = conn.execute(
                    "SELECT status, result, error, finished_seq FROM tickets WHERE id = ?", [event["eventId"]]
                ).fetchone()
            signed = f"{self.headers['webhook-id']}.{self.headers['webhook-timestamp']}.".encode() + body
            expected = "v1," + base64.b64encode(hmac.digest(key, signed, hashlib.sha256)).decode()
            received.append((event, row, self.headers["webhook-signature"] == expected))
            self.send_response(410 if path == "legacy" else 200)
            self.send_header("Content-Length", "0")
            self.end_headers()
            posted.set()

        def log_message(self, *_args):
            pass

    with HTTPServer(("127.0.0.1", 0), Receiver) as receiver:
        thread = threading.Thread(target=receiver.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{receiver.server_port}/callback"
            mcp, pk = demo["mcp"], demo["parkable"]
            if path == "legacy":
                legacy = pk.store.create("delay", {
                    "seconds": 0, "payload": "original", "callback_url": url, "callback_secret": secret,
                }, continuation="step-3")
                terminal = pk.store.create("delay", {"callback_url": url, "callback_secret": secret})
                assert pk.store.finish(terminal.id, "done", result={"old": True})
                mcp, pk = demo["create_server"]()
                assert pk.store.get(terminal.id).args == {}
                assert pk.store.get(terminal.id).check_response()["result"] == {"old": True}
                assert pk.store.get(legacy.id).args == {"seconds": 0, "payload": "original"}
            async with Client(mcp) as client:
                if path == "legacy":
                    ticket_id = legacy.id
                    await client.call_tool("check_ticket", {"ticket_id": ticket_id})  # recover the orphan
                else:
                    name = "start_delay_until" if path == "delay_until" else "start_delay"
                    work = {"at": "not-a-timestamp"} if path == "delay_until" else {
                        "seconds": 20 if path == "cancel" else 0, "payload": {"nested": ["payload"]},
                    }
                    start = (await client.call_tool(name, {
                        **work, "callback_url": url, "callback_secret": secret, "continuation": "step-3",
                    })).data
                    ticket_id = start["ticket_id"]
                    assert start["continuation"] == "step-3"
                    assert "callback_secret" not in pk.store.get(ticket_id).args
                    if path == "cancel":
                        assert (await client.call_tool("cancel_ticket", {"ticket_id": ticket_id})).data["cancelled"]
                assert await asyncio.to_thread(posted.wait, 2)
                await pk.drain_callbacks(timeout=2)
                check = (await client.call_tool("check_ticket", {"ticket_id": ticket_id})).data
        finally:
            receiver.shutdown()
            thread.join(timeout=2)

    [(event, row, verified)] = received
    committed_status, result, error, seq = row
    assert verified and seq is not None and check["status"] == committed_status == status
    assert event["name"] == "ticket.finished" and event["eventId"] == ticket_id and event["data"] == check
    assert check["continuation"] == "step-3"
    if status == "done":
        assert json.loads(result) == check["result"] and "callback" not in check["result"]
    else:
        assert error == check["error"]
    stored = pk.store.get(ticket_id)
    assert stored.callback_url is None and stored.callback_secret is None
