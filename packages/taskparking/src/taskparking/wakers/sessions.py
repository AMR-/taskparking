"""Origin-agent detection and session-id discovery.

Session discovery is adapted from the approach documented by
megamen32/agent-resume (MIT, https://github.com/megamen32/agent-resume):
  - Codex: ~/.codex/state_5.sqlite (table `threads`) or ~/.codex/session_index.jsonl
  - OpenCode: `session` table in ~/.local/share/opencode/*.db
  - Claude Code: filename stems in ~/.claude/projects/<encoded-cwd>/*.jsonl
Schemas change between versions, so each query is wrapped: a mismatch
degrades to "unknown session", never a crash. `taskparking whoami` shows
what was found.

Precedence: explicit session arg > env var > newest session for cwd.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

CLAUDE = "claude"
CODEX = "codex"
OPENCODE = "opencode"
UNKNOWN = "unknown"


def _parent_cmdline() -> str:
    try:
        ppid = os.getppid()
        if sys.platform.startswith("linux"):
            return Path(f"/proc/{ppid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
        out = subprocess.run(["ps", "-o", "command=", "-p", str(ppid)], capture_output=True, text=True,
                             timeout=2, check=False)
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
    # shell, so they don't count.
    user_settings = {"CODEX_HOME", "OPENCODE_CONFIG", "OPENCODE_CONFIG_DIR"}
    if any(k.startswith("CODEX_") and k not in user_settings for k in env):
        return CODEX
    if any(k.startswith("OPENCODE") and k not in user_settings for k in env):
        return OPENCODE
    return UNKNOWN


def _encode_claude_cwd(cwd: str) -> str:
    # Claude Code names the project dir by replacing path separators and dots with '-'.
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


def _newest_first(directory: Path, pattern: str) -> list[Path]:
    candidates = []
    for path in directory.glob(pattern):
        try:
            if path.is_file():
                candidates.append((path.stat().st_mtime, path))
        except OSError:
            continue
    return [path for _, path in sorted(candidates, reverse=True)]


def _records(path: Path) -> Iterator[dict[str, Any]]:
    try:
        with path.open("rb") as stream:
            for line in stream:
                try:
                    rec = json.loads(line)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if isinstance(rec, dict):
                    yield rec
    except OSError:
        return


def claude_session(cwd: str | None, env: dict[str, str] | None = None, home: Path | None = None) -> str | None:
    env = os.environ if env is None else env
    if env.get("CLAUDE_CODE_SESSION_ID"):
        return env["CLAUDE_CODE_SESSION_ID"]
    if not cwd or not Path(cwd).is_absolute():
        return None
    home = home or Path.home()
    d = home / ".claude" / "projects" / _encode_claude_cwd(cwd)
    for path in _newest_first(d, "*.jsonl"):
        # The encoded directory name is not unique (e.g. /a/b and /a-b).
        recorded = None
        for rec in _records(path):
            entry_cwd = rec.get("cwd")
            if isinstance(entry_cwd, str) and entry_cwd:
                recorded = entry_cwd
        if recorded == cwd:
            return path.stem
    return None


def _codex_home(home: Path | None) -> Path:
    if home is None and os.environ.get("CODEX_HOME"):
        return Path(os.environ["CODEX_HOME"]).expanduser()
    return (home or Path.home()) / ".codex"


def codex_session(cwd: str | None, home: Path | None = None) -> str | None:
    if not cwd or not Path(cwd).is_absolute():
        return None
    chome = _codex_home(home)
    db = chome / "state_5.sqlite"
    if db.exists():
        sid = _newest_row(db, "threads", ("id", "thread_id", "uuid"), ("cwd", "directory", "working_dir"),
                          ("updated_at", "last_active", "ts", "created_at"), cwd)
        if sid:
            return sid
    idx = chome / "session_index.jsonl"
    best: tuple[str, str] | None = None
    for rec in _records(idx):
        sid = rec.get("id") or rec.get("thread_id") or rec.get("session_id")
        if not isinstance(sid, str) or not sid or rec.get("cwd") != cwd:
            continue
        ts = str(rec.get("updated_at") or rec.get("ts") or rec.get("created_at") or "")
        if best is None or ts >= best[0]:
            best = (ts, sid)
    return best[1] if best else None


def opencode_session(cwd: str | None, home: Path | None = None) -> str | None:
    if not cwd or not Path(cwd).is_absolute():
        return None
    home = home or Path.home()
    base = Path(os.environ.get("XDG_DATA_HOME", home / ".local" / "share")) / "opencode"
    if not base.is_dir():
        return None
    for db in _newest_first(base, "*.db"):
        sid = _newest_row(db, "session", ("id",), ("directory", "cwd", "path"),
                          ("time_updated", "updated_at", "time_created"), cwd)
        if sid:
            return sid
    return None


def _newest_row(db: Path, table: str, id_cols: tuple[str, ...], cwd_cols: tuple[str, ...],
                time_cols: tuple[str, ...], cwd: str) -> str | None:
    """Newest id in `table` for `cwd`, picking whichever scoped column names exist.
    Column names come from fixed tuples above and PRAGMA, never from input."""
    try:
        with closing(sqlite3.connect(db.absolute().as_uri() + "?mode=ro", uri=True)) as conn:
            cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            idcol = next((c for c in id_cols if c in cols), None)
            cwdcol = next((c for c in cwd_cols if c in cols), None)
            if not idcol or not cwdcol:
                return None
            tcol = next((c for c in time_cols if c in cols), None)
            q = (f"SELECT {idcol} FROM {table} WHERE {cwdcol} = ? COLLATE BINARY "
                 f"AND typeof({idcol}) = 'text' AND {idcol} != ''")
            if tcol:
                q += f" ORDER BY {tcol} DESC"
            row = conn.execute(q + " LIMIT 1", (cwd,)).fetchone()
            return row[0] if row else None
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
