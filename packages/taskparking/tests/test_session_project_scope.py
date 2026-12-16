import json
import os
import sqlite3
from contextlib import closing

import pytest

from taskparking.models import Parked
from taskparking.wakers import sessions
from taskparking.wakers.base import WakeContext
from taskparking.wakers.command import CommandWaker


def test_codex_sqlite_requires_a_matching_project(tmp_path):
    a, b = str(tmp_path / "a"), str(tmp_path / "b")
    root = tmp_path / "home with spaces#"
    codex = root / ".codex"
    codex.mkdir(parents=True)
    with closing(sqlite3.connect(codex / "state_5.sqlite")) as db, db:
        db.execute("CREATE TABLE threads (id TEXT, cwd TEXT COLLATE NOCASE, updated_at INTEGER)")
        db.executemany("INSERT INTO threads VALUES (?, ?, ?)", [
            ("project-a", a, 1),
            ("project-b", b, 2),
            ("unknown", None, 3),
            ("case-distinct", a.upper(), 4),
            (None, a, 5),
        ])
    assert sessions.codex_session(a, root) == "project-a"
    assert sessions.codex_session(b, root) == "project-b"
    assert sessions.codex_session(None, root) is None
    assert sessions.codex_session(str(tmp_path / "other"), root) is None


def test_codex_legacy_schema_only_falls_back_to_scoped_index_records(tmp_path):
    a, b = str(tmp_path / "a"), str(tmp_path / "b")
    codex = tmp_path / ".codex"
    codex.mkdir()
    with closing(sqlite3.connect(codex / "state_5.sqlite")) as db, db:
        db.execute("CREATE TABLE threads (id TEXT, updated_at INTEGER)")
        db.execute("INSERT INTO threads VALUES ('unscoped-db', 100)")
    assert sessions.codex_session(a, tmp_path) is None

    index = codex / "session_index.jsonl"
    rows = [
        {"session_id": "project-a", "cwd": a, "ts": "2026-01-01"},
        {"thread_id": "project-b", "cwd": b, "ts": "2026-01-02"},
        {"id": "unscoped-index", "ts": "2026-01-03"},
        {"id": "unscoped-empty", "cwd": "", "ts": "2026-01-04"},
        {"id": ["not-a-session-id"], "cwd": a, "ts": "2026-01-05"},
        None,
        [],
        123,
    ]
    index.write_bytes(("\n".join(map(json.dumps, rows)) + "\n").encode() + b"\xff\n")
    assert sessions.codex_session(a, tmp_path) == "project-a"
    assert sessions.codex_session(b, tmp_path) == "project-b"
    assert sessions.codex_session("relative", tmp_path) is None
    assert sessions.codex_session(None, tmp_path) is None


def test_opencode_legacy_schema_cannot_return_an_unscoped_session(tmp_path, monkeypatch):
    a = str(tmp_path / "a")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    data = tmp_path / "opencode"
    data.mkdir()
    with closing(sqlite3.connect(data / "old.db")) as db, db:
        db.execute("CREATE TABLE session (id TEXT, time_updated INTEGER)")
        db.execute("INSERT INTO session VALUES ('unscoped', 100)")
    assert sessions.opencode_session(a, tmp_path) is None
    with closing(sqlite3.connect(data / "scoped.db")) as db, db:
        db.execute("CREATE TABLE session (id TEXT, directory TEXT, time_updated INTEGER)")
        db.execute("INSERT INTO session VALUES ('project-a', ?, 1)", (a,))
    assert sessions.opencode_session(a, tmp_path) == "project-a"
    assert sessions.opencode_session(None, tmp_path) is None


def test_claude_encoded_folder_collision_requires_cwd_in_transcript(tmp_path):
    a, b = str(tmp_path / "a-b"), str(tmp_path / "a" / "b")
    encoded = sessions._encode_claude_cwd(a)
    assert encoded == sessions._encode_claude_cwd(b)
    folder = tmp_path / ".claude" / "projects" / encoded
    folder.mkdir(parents=True)
    for name, cwd, timestamp in [
        ("project-a", a, 1), ("project-b", b, 2), ("unscoped", None, 3),
    ]:
        path = folder / f"{name}.jsonl"
        path.write_text(json.dumps({"cwd": cwd}) + "\n")
        os.utime(path, (timestamp, timestamp))
    assert sessions.claude_session(a, {}, tmp_path) == "project-a"
    assert sessions.claude_session(b, {}, tmp_path) == "project-b"
    assert sessions.claude_session(None, {"CLAUDE_CODE_SESSION_ID": "explicit"}, tmp_path) == "explicit"


@pytest.mark.parametrize(("agent", "argv"), [
    ("claude", ["claude", "--print"]),
    ("codex", ["codex", "exec", "-C", "{cwd}"]),
    ("opencode", ["opencode", "run"]),
])
async def test_command_waker_runs_a_fresh_agent_only_in_a_known_project(cfg, tmp_path, monkeypatch, agent, argv):
    park = Parked("P-fresh", 0, "handoff", "timer", origin_agent=agent)
    ctx = WakeContext(park, "done", "prompt with spaces")
    calls = []

    class Process:
        pid = 123

        async def wait(self):
            return 0

    async def launch(*args, cwd, **kwargs):
        calls.append((list(args), cwd))
        return Process()

    monkeypatch.setattr("taskparking.wakers.command.asyncio.create_subprocess_exec", launch)
    waker = CommandWaker({})
    with pytest.raises(RuntimeError, match="no session ID or absolute project directory"):
        await waker.fire(ctx)
    assert not calls
    park.cwd = str(tmp_path / "a project")
    assert (await waker.fire(ctx))["state"] == "exited_0"
    assert calls == [([*(a.format(cwd=park.cwd) for a in argv), ctx.prompt], park.cwd)]
