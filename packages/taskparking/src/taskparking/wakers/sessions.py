"""Origin-agent detection and session-id discovery.

Session discovery is adapted from the approach documented by
megamen32/agent-resume (MIT, https://github.com/megamen32/agent-resume):
  - Codex: ~/.codex/state_5.sqlite (table `threads`) or ~/.codex/session_index.jsonl
  - OpenCode: `session` table in ~/.local/share/opencode/*.db
  - Claude Code: filename stems in ~/.claude/projects/<encoded-cwd>/*.jsonl
Column names below are best guesses from that README and public issues;
each query is wrapped so a schema change degrades to "unknown session",
never a crash.  VERIFY on your machine with `taskparking whoami`.

Precedence: explicit session arg > env var > newest session for cwd.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import closing
import subprocess
import sys
from pathlib import Path

CLAUDE = "claude"
CODEX = "codex"
OPENCODE = "opencode"
UNKNOWN = "unknown"


def _parent_cmdline() -> str:
    try:
        ppid = os.getppid()
        if sys.platform.startswith("linux"):
            return Path(f"/proc/{ppid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
        out = subprocess.run(["ps", "-o", "command=", "-p", str(ppid)], capture_output=True, text=True, timeout=2)
        return out.stdout.strip()
    except Exception:  # noqa: BLE001
        return ""


def detect_agent(env: dict[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    if env.get("CLAUDECODE") or env.get("CLAUDE_CODE_SESSION_ID") or env.get("CLAUDE_CODE_ENTRYPOINT"):
        return CLAUDE
    # The parent process is the most reliable signal: it's the agent that launched this stdio server.
    parent = _parent_cmdline().lower()
    for agent in (CLAUDE, CODEX, OPENCODE):
        if re.search(rf"(^|[/\s]){agent}(\s|$)", parent):
            return agent
    # Env markers next. CODEX_HOME / OPENCODE_CONFIG are user settings that may be exported in any
    # shell, so they don't count. VERIFY: the variables each agent actually sets for its MCP servers.
    user_settings = {"CODEX_HOME", "OPENCODE_CONFIG", "OPENCODE_CONFIG_DIR"}
    if any(k.startswith("CODEX_") and k not in user_settings for k in env):
        return CODEX
    if any(k.startswith("OPENCODE") and k not in user_settings for k in env):
        return OPENCODE
    return UNKNOWN


def _encode_claude_cwd(cwd: str) -> str:
    # Claude Code names the project dir by replacing path separators and dots with '-'.
    # VERIFY against ~/.claude/projects on your machine.
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


def _newest(paths: list[Path]) -> Path | None:
    paths = [p for p in paths if p.is_file()]
    return max(paths, key=lambda p: p.stat().st_mtime) if paths else None


def claude_session(cwd: str | None, env: dict[str, str] | None = None, home: Path | None = None) -> str | None:
    env = os.environ if env is None else env
    if env.get("CLAUDE_CODE_SESSION_ID"):
        return env["CLAUDE_CODE_SESSION_ID"]
    if not cwd:
        return None
    home = home or Path.home()
    d = home / ".claude" / "projects" / _encode_claude_cwd(cwd)
    if not d.is_dir():
        return None
    p = _newest(list(d.glob("*.jsonl")))
    return p.stem if p else None


def _codex_home(home: Path | None) -> Path:
    if home is None and os.environ.get("CODEX_HOME"):
        return Path(os.environ["CODEX_HOME"]).expanduser()
    return (home or Path.home()) / ".codex"


def codex_session(cwd: str | None, home: Path | None = None) -> str | None:
    chome = _codex_home(home)
    db = chome / "state_5.sqlite"
    if db.exists():
        sid = _newest_row(db, "threads", ("id", "thread_id", "uuid"), ("cwd", "directory", "working_dir"),
                          ("updated_at", "last_active", "ts", "created_at"), cwd)
        if sid:
            return sid
    idx = chome / "session_index.jsonl"
    if idx.exists():
        best: tuple[str, str] | None = None
        try:
            for line in idx.read_text().splitlines():
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                sid = rec.get("id") or rec.get("thread_id") or rec.get("session_id")
                if not sid:
                    continue
                if cwd and rec.get("cwd") and rec["cwd"] != cwd:
                    continue
                ts = str(rec.get("updated_at") or rec.get("ts") or rec.get("created_at") or "")
                if best is None or ts >= best[0]:
                    best = (ts, str(sid))
        except OSError:
            return None
        return best[1] if best else None
    return None


def opencode_session(cwd: str | None, home: Path | None = None) -> str | None:
    home = home or Path.home()
    base = Path(os.environ.get("XDG_DATA_HOME", home / ".local" / "share")) / "opencode"
    if not base.is_dir():
        return None
    for db in sorted(base.glob("*.db"), key=lambda p: p.stat().st_mtime, reverse=True):
        sid = _newest_row(db, "session", ("id",), ("directory", "cwd", "path"),
                          ("time_updated", "updated_at", "time_created"), cwd)
        if sid:
            return sid
    return None


def _newest_row(db: Path, table: str, id_cols: tuple[str, ...], cwd_cols: tuple[str, ...],
                time_cols: tuple[str, ...], cwd: str | None) -> str | None:
    """Newest id in `table` (optionally for `cwd`), picking whichever column names exist.
    Column names come from fixed tuples above and PRAGMA, never from input."""
    try:
        with closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            idcol = next((c for c in id_cols if c in cols), None)
            if not idcol:
                return None
            cwdcol = next((c for c in cwd_cols if c in cols), None)
            tcol = next((c for c in time_cols if c in cols), None)
            q = f"SELECT {idcol} AS id FROM {table}"
            params: list[str] = []
            if cwd and cwdcol:
                q += f" WHERE {cwdcol} = ?"
                params.append(cwd)
            if tcol:
                q += f" ORDER BY {tcol} DESC"
            row = conn.execute(q + " LIMIT 1", params).fetchone()
            return str(row["id"]) if row else None
    except sqlite3.Error:
        return None


def current_session(agent: str, cwd: str | None, env: dict[str, str] | None = None, home: Path | None = None) -> str | None:
    if agent == CLAUDE:
        return claude_session(cwd, env, home)
    if agent == CODEX:
        return codex_session(cwd, home)
    if agent == OPENCODE:
        return opencode_session(cwd, home)
    return None
